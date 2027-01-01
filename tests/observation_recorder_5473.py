"""A recorder for `engram_add_observation` (part of #5473, PR A: the body is cut into prepare / write / answer).

Not a test file: it has no `test_` prefix and is imported by `test_observation_recorded_5473.py` and
`test_observation_recorder_control_5473.py`.

What it does. A FIXED list of calls (`CASES`) is replayed, each in a fresh store with the stub embedder, the stub DNS and a
counter clock, and what the call did is written down on these surfaces:

  reply                    the reply bytes (a refusal text, or the text of an exception that came out)
  nodes, edges,            the rows the call ADDED or CHANGED in these tables, and the ids it removed, compared with the
  edit_history,            store as the case's fixtures left it (`fixture`: a digest of that store, so that a fixture that
  sequences,               drifts is seen). The fixtures are written by SQL, never by the code under test.
  embedding_restore_state
  anchoring_log            the lines in the anchoring log file
  events                   what the call handed to the event emitter and to the telemetry store
  calls                    the ordered side effects: embedder texts, DNS hosts, read-backs, similarity search, polarity,
                           thresholds, anchoring-log writes, the event
  stderr                   what the call printed to stderr

Times are replaced by `<T1>`, `<T2>`, ... in order of first appearance (two equal times stay equal, two different
ones stay different), the folder of the test by `<TMP>`, a stored vector by a short digest. Ids are NOT replaced: in a fresh
store they are the same every time, and an id that moves is a difference.

The recordings are made on the code BEFORE the cut (`ENGRAM_WRITE_RECORDINGS=1`, refused once `_observation_write` exists) and
committed as data in `tests/data/observation_recordings_5473.jsonl`: one line per case, after a first line with
the long strings that repeat (`pack`). Plain text, about 420 KB. They are the expected value of
every case the cut must leave alone. Where the cut changes a reply on purpose (R5, R7, R8 of the spec), the cell that
compares says so and writes the expected value by hand.
"""
from __future__ import annotations

import contextlib
import hashlib
import io
import json
import os
import re
import sqlite3
import subprocess
import sys
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable, Optional

from test_observation_one_transaction_5473 import CLAIM, INTERP, QUOTE, TITLE, URL, Env, Rec, _vec  # noqa: F401

DATA_FILE = Path(__file__).resolve().parent / "data" / "observation_recordings_5473.jsonl"
EVENT = "the quarry will close before the end of autumn"
SURFACES = ("reply", "nodes", "edges", "edit_history", "sequences", "embedding_restore_state",
            "anchoring_log", "events", "calls", "stderr", "fixture")
_TABLES = (("nodes", "id"), ("edges", "id"), ("edit_history", "id"), ("sequences", "node_type"),
           ("embedding_restore_state", "singleton_key"))


# --- the environment -----------------------------------------------------------------------------------------------


def build_env(tmp_path, mp) -> Env:
    """What the `env` fixture does, for a caller that builds many stores in one test."""
    mp.delenv("ENGRAM_NO_EMBEDDINGS", raising=False)
    for key in list(sys.modules):
        if key == "server" or key.startswith("engram_"):
            del sys.modules[key]
    import server
    server._configure_paths(str(tmp_path))
    server._ensure_data_dir()
    core = sys.modules["engram_core"]
    obs = server._observation_mod
    core._get_db().close()
    env = Env(server, core, obs, Rec(), mp, tmp_path)
    env.arm_dns()
    env.arm_embedder()
    return env


class Knobs:
    """What a case may switch on before its call; read by the wrappers `arm_recorder` installs."""

    def __init__(self):
        self.polarity = None          # callable(claim, matches) -> dict, or None for the real one
        self.verify_override = None   # callable(node_id, field) -> (verdict, detail) or None
        self.log_boom = False         # the anchoring-log writer raises
        self.thresholds_raise = False
        self.emitted: list = []


def arm_recorder(env) -> Knobs:
    core, obs, mp, rec = env.core, env.obs, env.mp, env.rec
    knobs = Knobs()
    env.knobs = knobs

    base = datetime(2030, 1, 1, tzinfo=timezone.utc)
    tick = {"n": 0}

    def now():
        tick["n"] += 1
        return (base + timedelta(seconds=tick["n"])).isoformat()

    mp.setattr(core, "_now", now)

    def emit(**kw):
        rec.events.append(("emit", kw.get("event_type")))
        knobs.emitted.append(["emit", kw.get("event_type"), kw.get("level"), kw.get("data"), kw.get("site")])
        return "uid"

    def telemetry(manifest_id, event_type, fields=None):
        knobs.emitted.append(["telemetry", manifest_id, event_type, fields])
        return True

    mp.setattr(obs, "emit_if_initialized", emit)
    mp.setattr(obs, "write_telemetry_record", telemetry)
    env.arm_similar_recorder()

    real_verify = core.verify_write_durability

    def verify(conn, node_id, claim_field="claim"):
        rec.events.append(("verify", node_id, claim_field))
        if knobs.verify_override is not None:
            got = knobs.verify_override(node_id, claim_field)
            if got is not None:
                return got
        return real_verify(conn, node_id, claim_field=claim_field)

    mp.setattr(core, "verify_write_durability", verify)
    real_log = obs._log_anchoring_advisory

    def log(entry):
        rec.events.append(("log", entry.get("node_id")))
        if knobs.log_boom:
            raise RuntimeError("log disk full")
        return real_log(entry)

    mp.setattr(obs, "_log_anchoring_advisory", log)

    real_polarity = obs._compute_polarity_alerts

    def polarity(claim, matches):
        rec.events.append(("polarity", len(matches)))
        if knobs.polarity is not None:
            return knobs.polarity(claim, matches)
        return real_polarity(claim, matches)

    mp.setattr(obs, "_compute_polarity_alerts", polarity)

    real_thresholds = core._get_thresholds_config

    def thresholds():
        rec.events.append(("thresholds",))
        if knobs.thresholds_raise:
            raise RuntimeError("thresholds planted failure")
        return real_thresholds()

    mp.setattr(core, "_get_thresholds_config", thresholds)
    return knobs


# --- fixtures: rows written by SQL, never by the code under test -----------------------------------------------------

T_FIX = "2026-01-01T00:00:00+00:00"


def fx_evidence(env, url=URL, title=TITLE, metadata="{}") -> str:
    core = env.core
    conn = core._get_db()
    try:
        node_id = core._next_id(conn, "evidence")
        conn.execute(
            "INSERT INTO nodes (id, type, created_at, source_url, source_title, source_domain, source_accessed, "
            "metadata, source_type) VALUES (?, 'evidence', ?, ?, ?, 'example.org', ?, ?, ?)",
            (node_id, T_FIX, url, title, T_FIX, metadata, core._infer_source_type(url)))
        conn.commit()
    finally:
        conn.close()
    return node_id


def fx_observation(env, claim, evidence_id, embed=False) -> str:
    core = env.core
    conn = core._get_db()
    try:
        node_id = core._next_id(conn, "observation_factual")
        conn.execute(
            "INSERT INTO nodes (id, type, claim, created_at, evidence_id, quoted_text, interpretation, quote_type, "
            "confidence, confidence_history, metadata, importance_base, importance_score, recall_turn) "
            "VALUES (?, 'observation_factual', ?, ?, ?, 'an older quote', 'an older reading', 'attributed_analysis', "
            "0.7, '[]', '{}', 0.5, 0.5, 0)", (node_id, claim, T_FIX, evidence_id))
        conn.execute("INSERT INTO edges (source_id, target_id, relation, created_at) VALUES (?, ?, 'cites', ?)",
                     (node_id, evidence_id, T_FIX))
        if embed:
            core._stamp_new_node(conn, node_id, confidence=0.7, surprise=0.0)
        conn.commit()
    finally:
        conn.close()
    return node_id


def fx_prediction(env, event=EVENT, current=1) -> str:
    core = env.core
    conn = core._get_db()
    try:
        node_id = core._next_id(conn, "prediction")
        conn.execute("INSERT INTO nodes (id, type, predicted_event, status, created_at, is_current) "
                     "VALUES (?, 'prediction', ?, 'open', ?, ?)", (node_id, event, T_FIX, current))
        conn.commit()
    finally:
        conn.close()
    return node_id


def fx_person(env, name="Zora Quill") -> str:
    core = env.core
    conn = core._get_db()
    try:
        node_id = core._next_id(conn, "person")
        conn.execute("INSERT INTO nodes (id, type, created_at, metadata) VALUES (?, 'person', ?, ?)",
                     (node_id, T_FIX, json.dumps({"name": name, "aliases": []})))
        conn.commit()
    finally:
        conn.close()
    return node_id


def fx_file(env, name="page.md", text=None) -> str:
    folder = Path(env.tmp) / "sources"
    folder.mkdir(exist_ok=True)
    path = folder / name
    path.write_text(text if text is not None else f"Header line.\n{QUOTE}\nFooter line.\n", encoding="utf-8")
    return "file://" + str(path)


def fx_git_file(env, commit=False) -> str:
    """A file inside a git repository of its own: untracked (`commit` False) or committed."""
    folder = Path(env.tmp) / "gitsrc"
    folder.mkdir(exist_ok=True)
    path = folder / "page.md"
    path.write_text(f"Header line.\n{QUOTE}\nFooter line.\n", encoding="utf-8")
    ident = {"GIT_AUTHOR_NAME": "recorder", "GIT_AUTHOR_EMAIL": "recorder@example.org",
             "GIT_COMMITTER_NAME": "recorder", "GIT_COMMITTER_EMAIL": "recorder@example.org"}
    run_env = {**os.environ, **ident}
    subprocess.run(["git", "init", "-q", str(folder)], check=True, env=run_env)
    if commit:
        subprocess.run(["git", "-C", str(folder), "add", "page.md"], check=True, env=run_env)
        subprocess.run(["git", "-C", str(folder), "-c", "commit.gpgsign=false", "commit", "-q", "-m", "page"],
                       check=True, env=run_env)
    return "file://" + str(path)


def fx_session(env, sid="rec-session-1") -> str:
    path = Path(env.tmp) / "sources" / "session.jsonl"
    path.parent.mkdir(exist_ok=True)
    path.write_text(json.dumps({"type": "user", "text": QUOTE}) + "\n", encoding="utf-8")
    folder = Path(env.core.DATA_DIR) / "sessions"
    folder.mkdir(parents=True, exist_ok=True)
    (folder / f"{sid}.json").write_text(json.dumps(
        {"session_id": sid, "transcript_path": str(path), "started_at": "2026-07-10T12:00:00+00:00"}))
    return sid


# --- the state of the store -------------------------------------------------------------------------------------------


def snapshot(env) -> dict:
    """Every row of the compared tables by key; a column that holds NULL or its schema default is left out."""
    conn = sqlite3.connect(str(env.core.DB_PATH))
    conn.row_factory = sqlite3.Row
    try:
        out = {}
        for table, key in _TABLES:
            defaults = {}
            for col in conn.execute(f"PRAGMA table_info({table})"):
                raw = col["dflt_value"]
                defaults[col["name"]] = None if raw is None else (
                    raw.strip("'") if raw.startswith("'") else (float(raw) if "." in raw else int(raw)
                                                                if raw.lstrip("-").isdigit() else raw))
            rows = {}
            for row in conn.execute(f"SELECT * FROM {table} ORDER BY rowid"):
                d = {}
                for col in row.keys():
                    value = row[col]
                    if value is None or (col in defaults and defaults[col] is not None and value == defaults[col]):
                        continue
                    if col == "embedding":
                        value = "vec:" + hashlib.sha256(str(value).encode()).hexdigest()[:10]
                    d[col] = value
                rows[str(row[key])] = d
            out[table] = rows
        return out
    finally:
        conn.close()


def delta(before: dict, after: dict) -> dict:
    """What the call did to each table: rows added (with their key), rows changed (column: [before, after]), keys removed.
    A part with nothing in it is left out, and a table with nothing in it too."""
    out = {}
    for table, _key in _TABLES:
        b, a = before[table], after[table]
        part = {}
        added = [dict(row, _key=k) for k, row in a.items() if k not in b]
        if added:
            part["added"] = added
        changed = []
        for k, row in a.items():
            if k in b and row != b[k]:
                cols = sorted(set(row) | set(b[k]))
                changed.append({"_key": k, **{c: [b[k].get(c), row.get(c)] for c in cols if b[k].get(c) != row.get(c)}})
        if changed:
            part["changed"] = changed
        removed = [k for k in b if k not in a]
        if removed:
            part["removed"] = removed
        if part:
            out[table] = part
    return out


# --- normalising ------------------------------------------------------------------------------------------------------

_TIME = re.compile(r"\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:\+00:00|Z)?")


# A float that has ten digits or more after the point is rounded to nine significant digits: libm's `pow`, a vector
# library and SQLite (3.52 and later prints a REAL with 17 digits) are not the same on every machine.
_LONG_FLOAT = re.compile(r"(?<![\w.])-?\d+\.\d{10,}(?:[eE][-+]?\d+)?")


def _round_float(value: float) -> float:
    return float(f"{value:.9g}")


class Norm:
    """Replaces what depends on the machine or the moment: times, the folder of the test, long floats."""

    def __init__(self, env):
        self.times: dict = {}
        tmp = str(env.tmp)
        self.paths = sorted({tmp, os.path.realpath(tmp)}, key=len, reverse=True)

    def s(self, text: str) -> str:
        for p in self.paths:
            text = text.replace(p, "<TMP>")

        def tag(m):
            return f"<T{self.times.setdefault(m.group(0), len(self.times) + 1)}>"

        text = _TIME.sub(tag, text)
        return _LONG_FLOAT.sub(lambda m: repr(_round_float(float(m.group(0)))), text)

    def walk(self, obj):
        if isinstance(obj, float):
            return _round_float(obj)
        if isinstance(obj, str):
            return self.s(obj)
        if isinstance(obj, dict):
            return {k if not isinstance(k, str) else self.s(k): self.walk(v) for k, v in obj.items()}
        if isinstance(obj, (list, tuple)):
            return [self.walk(v) for v in obj]
        return obj


def _anchoring_lines(env) -> list:
    path = Path(env.core.DATA_DIR) / "anchoring_advisory.jsonl"
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text().splitlines() if line.strip()]


# --- a case and its replay --------------------------------------------------------------------------------------------


@dataclass
class Case:
    name: str
    call: Callable                      # (env, ctx) -> reply text
    setup: Optional[Callable] = None    # (env) -> ctx dict; may arm stubs


def replay(case: Case, tmp_path, mp) -> dict:
    env = build_env(tmp_path, mp)
    knobs = arm_recorder(env)
    ctx = case.setup(env) if case.setup else {}
    before = snapshot(env)
    env.rec.events.clear()
    knobs.emitted.clear()
    err = io.StringIO()
    with contextlib.redirect_stderr(err):
        try:
            reply = case.call(env, ctx)
        except Exception as exc:  # noqa: BLE001 -- what came out is what is recorded
            # the text of an encoding error differs between Python versions: its type is what is recorded
            reply = f"RAISED {type(exc).__name__}" + ("" if isinstance(exc, UnicodeError) else f": {exc}")
    return observe_after(env, knobs, before, reply, err.getvalue())


def observe_after(env, knobs, before: dict, reply: str, stderr: str) -> dict:
    after = snapshot(env)
    norm = Norm(env)
    text = norm.s(reply)
    rec = {"reply": stored_reply(text)}
    changes = delta(before, after)
    for table in ("nodes", "edges", "edit_history", "sequences", "embedding_restore_state"):
        rec[table] = norm.walk(changes.get(table, {}))
    rec["anchoring_log"] = norm.walk(_anchoring_lines(env))
    rec["events"] = norm.walk(knobs.emitted)
    rec["calls"] = norm.walk([list(e) for e in env.rec.events])
    rec["stderr"] = norm.s(stderr)
    fixture_norm = Norm(env)
    rec["fixture"] = hashlib.sha256(
        json.dumps(fixture_norm.walk(before), sort_keys=True).encode()).hexdigest()[:12]
    return rec


def stored_reply(text: str):
    """The reply as the file keeps it: the parsed object when `json.dumps` of it gives the same bytes again (the
    key order is the object's order), else the text itself."""
    try:
        parsed = json.loads(text)
        if json.dumps(parsed) == text:
            return parsed
    except ValueError:
        pass
    return text


def reply_text(stored) -> str:
    return stored if isinstance(stored, str) else json.dumps(stored)


_MIN_SHARED = 30   # a string value at least this long that occurs twice or more goes into the table
_REF = re.compile(r"^\u00a7(\d+)$")


def _strings(obj, into: list):
    if isinstance(obj, str):
        into.append(obj)
    elif isinstance(obj, dict):
        for v in obj.values():
            _strings(v, into)
    elif isinstance(obj, list):
        for v in obj:
            _strings(v, into)


def _swap(obj, fn):
    if isinstance(obj, str):
        return fn(obj)
    if isinstance(obj, dict):
        return {k: _swap(v, fn) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_swap(v, fn) for v in obj]
    return obj


def pack(records: dict) -> list:
    """The lines of the data file: first the table of long strings that repeat (the same hint text, the same warning
    in a hundred replies), then one line per case with each such string replaced by `\u00a7<index>`. Nothing is lost:
    `load_recordings` puts the strings back."""
    seen: list = []
    for record in records.values():
        _strings(record, seen)
    assert not any(_REF.match(t) for t in seen), "a recorded string looks like a reference"
    counts: dict = {}
    for t in seen:
        if len(t) >= _MIN_SHARED:
            counts[t] = counts.get(t, 0) + 1
    table = [t for t, n in counts.items() if n >= 2]
    index = {t: i for i, t in enumerate(table)}
    lines = [json.dumps({"strings": table}, separators=(",", ":"))]
    for name, record in records.items():
        packed = _swap(record, lambda t: f"\u00a7{index[t]}" if t in index else t)
        lines.append(json.dumps({"case": name, "record": packed}, separators=(",", ":")))
    return lines


def write_recordings(path: Path, records: dict) -> None:
    """The data file: the lines of `pack`, plain text (a file a scanner can read and a diff can show)."""
    path.write_text("\n".join(pack(records)) + "\n", encoding="utf-8")


def load_recordings() -> dict:
    lines = DATA_FILE.read_text(encoding="utf-8").splitlines()
    table = json.loads(lines[0])["strings"]

    def expand(t):
        m = _REF.match(t)
        return table[int(m.group(1))] if m else t

    out = {}
    for line in lines[1:]:
        entry = json.loads(line)
        out[entry["case"]] = _swap(entry["record"], expand)
    return out


def differing_surfaces(recorded: dict, actual: dict) -> list:
    """The surfaces on which two records differ. The reply is compared as bytes (key order counts)."""
    out = []
    for s in SURFACES:
        a, b = recorded.get(s), actual.get(s)
        if s == "reply":
            a, b = reply_text(a), reply_text(b)
        if a != b:
            out.append(s)
    return out


# --- the calls ------------------------------------------------------------------------------------------------------


def P(**over) -> dict:
    p = dict(url=URL, title=TITLE, quoted_text=QUOTE, interpretation=INTERP, claim=CLAIM,
             quote_type="attributed_analysis")
    p.update(over)
    return p


def _resolve(over: dict, env, ctx: dict) -> dict:
    return {k: (v(env, ctx) if callable(v) else v) for k, v in over.items()}


def call(**over):
    """One add_observation call; a value that is a function is called with (env, ctx)."""
    def run(env, ctx):
        return env.obs._add_observation_impl(**P(**_resolve(over, env, ctx)))
    return run


def call_raw(**kw):
    def run(env, ctx):
        return env.obs._add_observation_impl(**_resolve(kw, env, ctx))
    return run


def items_json(items):
    return json.dumps(items)


def item(claim=CLAIM, **over):
    d = {"quoted_text": QUOTE, "interpretation": INTERP, "claim": claim, "quote_type": "attributed_analysis"}
    d.update(over)
    return d


def batch(items, **over):
    def run(env, ctx):
        kw = dict(url=URL, title=TITLE)
        kw.update(_resolve(over, env, ctx))
        return env.obs._add_observation_batch_impl(observations_json=json.dumps(items), **kw)
    return run


def combine(*setups):
    """One setup that runs each of `setups` with (env, ctx); what they return is merged into ctx."""
    def run(env):
        ctx = {}
        for s in setups:
            got = s(env, ctx)
            if got:
                ctx.update(got)
        return ctx
    return run


# individual setups: (env, ctx) -> dict
def s_found(env, ctx):
    return {"ev": fx_evidence(env)}


def s_found_meta(raw):
    def run(env, ctx):
        return {"ev": fx_evidence(env, metadata=raw)}
    return run


def s_pred(current=1):
    def run(env, ctx):
        return {"pred": fx_prediction(env, current=current)}
    return run


def s_polarity(env, ctx):
    env.knobs.polarity = lambda claim, matches: {matches[0]["id"]: "POLARITY_ALERT planted contradiction. "}


def s_embed_fail(match):
    def run(env, ctx):
        env.arm_embedder(fail_for=match)
    return run


def s_embed_unavailable(env, ctx):
    env.mp.setattr(env.core._embedder, "is_available", lambda: False)


def s_switch_model_when(match):
    """The embedding model changes after the vector of the text `match` is made: the store step refuses by name."""
    def run(env, ctx):
        env.arm_embedder(on_embed=lambda text: env.switch_embedding_model() if match(text) else None)
    return run


def s_verify(field, verdict):
    """The read-back of `field` answers `verdict` (a core constant name)."""
    def run(env, ctx):
        env.knobs.verify_override = (
            lambda nid, f: (getattr(env.core, verdict), {"planted": True}) if f == field else None)
    return run


def _match(env, i, similarity, evidence_id, kind="semantic", claim=None):
    m = {"id": f"ob_9{i:03d}", "claim": claim or f"an older claim number {i}", "confidence": 0.8,
         "match_type": kind, "evidence_id": evidence_id, "recall_summary": None, "recall_keywords": None}
    if kind == "semantic":
        m["similarity"] = similarity
    return m


def s_similar(make, ran="full", reason=None):
    """The similarity search answers `make(env, ctx)` (a list of match dicts) and says it ran as `ran`."""
    def run(env, ctx):
        matches = make(env, ctx)

        def fake(conn, claim, *, probe_vector, type_filter, extra_columns=(), extra_metadata_keys=(), outcome=None):
            env.rec.events.append(("similar",))
            if outcome is not None:
                outcome["ran"], outcome["reason"] = ran, reason
            return [dict(m) for m in matches]

        env.mp.setattr(env.core, "_similar_existing_matches", fake)
    return run


def s_file(env, ctx):
    return {"file": fx_file(env)}


def s_file_evidence(env, ctx):
    return {"fev": fx_evidence(env, url=fx_file(env), title="a local page")}


def s_git_file(commit=False):
    def run(env, ctx):
        return {"gitfile": fx_git_file(env, commit=commit)}
    return run


def s_git_evidence(commit=False):
    def run(env, ctx):
        url = fx_git_file(env, commit=commit)
        return {"gitfile": url, "gev": fx_evidence(env, url=url, title="a git page")}
    return run


def s_session(env, ctx):
    return {"sid": fx_session(env)}


def s_prepare_text_changed(match):
    """The vector of a text that `match` selects is made of another text than the row will hold."""
    def run(env, ctx):
        real = env.core.prepare_write_embedding

        def wrapped(text, row_text=None):
            return real(text + " (planted)" if match(text) else text, row_text)

        env.mp.setattr(env.core, "prepare_write_embedding", wrapped)
    return run


def s_other_connection(sql, params_of=lambda ctx: ()):
    """Another connection runs `sql` and commits when the similarity search runs: after the call has read what it
    reads first (the evidence row), before its first write."""
    def run(env, ctx):
        real = env.core._similar_existing_matches
        done = {"d": False}

        def interfering(*a, **k):
            if not done["d"]:
                done["d"] = True
                conn = sqlite3.connect(str(env.core.DB_PATH))
                try:
                    conn.execute(sql, params_of(ctx))
                    conn.commit()
                finally:
                    conn.close()
            return real(*a, **k)

        env.mp.setattr(env.core, "_similar_existing_matches", interfering)
    return run


def s_row_added_after_plan(metadata="{}"):
    """The plan says the url is new; then another writer adds a row for it."""
    def run(env, ctx):
        real = env.obs._evidence_plan

        def plan_then_a_row_appears(*a, **k):
            plan = real(*a, **k)
            if plan["status"] == "new":
                ctx["ev"] = fx_evidence(env, title="another writer's title", metadata=metadata)
            return plan

        env.mp.setattr(env.obs, "_evidence_plan", plan_then_a_row_appears)
    return run


def s_raise(owner, name, exc=RuntimeError("planted failure")):
    def run(env, ctx):
        def boom(*a, **k):
            raise exc
        env.mp.setattr(getattr(env, owner), name, boom)
    return run


# --- a fault at the n-th statement of the write ----------------------------------------------------------------------

_WRITE_VERBS = ("BEGIN", "INSERT", "UPDATE", "DELETE", "REPLACE", "SAVEPOINT")


def arm_fault(env, target: int, only_item: Optional[int] = None) -> dict:
    """Make the `target`-th statement of the write fail (sqlite3.OperationalError, raised before the statement runs).

    The connections are of a class whose `execute` counts. Counting starts at the first write statement of any
    connection and stops at the first COMMIT (so the read-backs after it are not faulted). `only_item`: for a batch,
    count only while the item with that index is being processed. `target` 0 faults nothing; `state["n"]` is the
    number of statements counted. (A fault made with the connection's interrupt would make SQLite roll the whole
    transaction back by itself, which is not the failure under test.)
    """
    core, obs = env.core, env.obs
    state = {"started": False, "done": False, "n": 0, "item": -1, "faulted": None}
    real_connect = sqlite3.connect

    class Faulty(sqlite3.Connection):
        def execute(self, sql, *args):
            if not state["done"] and (only_item is None or state["item"] == only_item):
                words = sql.lstrip().split(None, 1)
                verb = words[0].upper().rstrip(";") if words else ""
                if not state["started"] and verb in _WRITE_VERBS:
                    state["started"] = True
                if state["started"]:
                    if verb == "COMMIT":
                        state["done"] = True
                    else:
                        state["n"] += 1
                        if state["n"] == target:
                            state["faulted"] = " ".join(sql.split())
                            raise sqlite3.OperationalError(f"planted fault at statement {target}")
            return super().execute(sql, *args)

        def commit(self):
            if state["started"] and (only_item is None or state["item"] == only_item):
                state["done"] = True
            return super().commit()

    env.mp.setattr(sqlite3, "connect", lambda *a, **k: real_connect(*a, **{**k, "factory": Faulty}))
    real_impl = obs._add_observation_impl

    def counting(*a, **k):
        state["item"] += 1
        return real_impl(*a, **k)

    env.mp.setattr(obs, "_add_observation_impl", counting)
    return state


def s_fault(target, only_item=None):
    def run(env, ctx):
        ctx["fault"] = arm_fault(env, target, only_item)
    return run
