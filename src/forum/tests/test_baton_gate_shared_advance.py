"""Contract cells for the shared ``peer -> merge`` gate function (baton-on-board slice 1).

Written BEFORE the move (contract-first). The forum's strict gate composition
(``_advance_gate`` + ``_APPROVAL_BLOCKERS`` in ``forum/server.py``) becomes ONE
public function, ``baton_gate.advance_gate``, so a second caller (a gate helper
process) can run the very function the forum runs. The move changes no
behaviour: same inputs, same verdict, same message, same status, same ticket,
same log lines.

Two doors, one grid. For every row (one input state):

  door R = the HTTP routes: ``POST /api/projects/<pid>/advance`` and a
           merge-seat ``POST .../flip`` that resolves as the transition;
  door D = a direct call of ``baton_gate.advance_gate(...)`` with the same
           inputs and the forum's own off-texts.

R's cells pass at the base (they encode today's behaviour); D's cells and the
version-skew cells are the new contract. Each row's expectation is a literal
(kind / status / message word), and D is also compared against the advance
route's full ``(message, status)`` / ticket, so a divergence between the two
doors fails even where both would satisfy the literal.

Identities are SYNTHETIC; no real fleet name appears here.
"""

import json
import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Optional

import pytest

from forum import server as server_mod
from forum.coordination.markdown import parse_frontmatter
from forum.tests.test_baton_advance_api import (
    ANCHOR,
    AUTHOR,
    COLLEAGUE,
    MAP,
    OTHER,
    REPO,
    SEAT,
    World,
    rv,
)
from forum.tests.test_baton_text_injection import with_dup

A = "example-gh-colleague"
B = "example-gh-colleague-alt"
T = "2026-10-01T10:00:00Z"
T2 = "2026-10-01T11:00:00Z"
STRANGER = "example-agent-stranger"
UNLISTED = "example-agent-unlisted"


def _two_logins(world):
    data = json.loads(json.dumps(MAP))
    data["map"][COLLEAGUE] = [A, B]
    world.map_path.write_text(json.dumps(data))


# ---------------------------------------------------------------------------
# The grid
# ---------------------------------------------------------------------------

@dataclass
class Row:
    id: str
    expect: str                      # "pass" | "noop" | "refuse"
    status: int = 422                # refusal status
    word: str = ""                   # substring of the refusal message
    seed: dict = field(default_factory=dict)
    pre: Optional[Callable] = None   # world -> None, before seeding
    pid: str = "PR-9001"
    to: str = SEAT
    agent: str = COLLEAGUE           # the turn holder the routes act as
    mode: Optional[str] = None       # None | "on" | "off" (GITHUB_INTEGRATION)
    with_map: bool = True
    flip: bool = True                # does a merge-seat flip resolve as this transition?
    repo: str = REPO                 # the ticket's repo on a pass
    warn_word: str = ""              # substring expected in a pass's warnings


def _filler(n):
    return [rv(f"F{i}", "filler-user", "COMMENTED") for i in range(n)]


def _single(reviews=None, **gh):
    def pre(world):
        if reviews is not None:
            world.gh.reviews = reviews
        for k, v in gh.items():
            setattr(world.gh, k, v)
    return pre


def _two_with(blocker):
    """Two mapped logins: A is `approved_current`, B carries ``blocker``.

    `incomplete` comes from the review WALK (a full tenth page), so the fake
    swaps in a 1000-row filler list on the SECOND login's first page query."""
    def pre(world):
        _two_logins(world)
        appr = rv("R1", A, "APPROVED", ts=T)
        if blocker == "changes_requested":
            world.gh.reviews = [appr, rv("R2", B, "CHANGES_REQUESTED", ts=T2)]
        elif blocker == "ambiguous":
            world.gh.reviews = [appr, rv("R2", B, "APPROVED", ts=T), rv("R3", B, "CHANGES_REQUESTED", ts=T)]
        elif blocker == "unknown":
            world.gh.reviews = [appr, rv("R2", B, "APPROVED", ts=None)]
        else:
            world.gh.reviews = [appr]
            seen = []

            def swap():
                seen.append(1)
                if len(seen) == 2:
                    world.gh.reviews = _filler(1000)
            world.gh.on_review_query = swap
    return pre


def _unlisted_seed():
    return {"colleague": UNLISTED, "turn": UNLISTED,
            "participants": (AUTHOR, UNLISTED, SEAT)}


ROWS = [
    Row("approved_current", "pass"),
    Row("changes_requested", "refuse", word="changes_requested", pre=_single([
        rv("R1", A, "APPROVED", ts=T), rv("R2", A, "CHANGES_REQUESTED", ts=T2)])),
    Row("ambiguous", "refuse", word="ambiguous", pre=_single([
        rv("R1", A, "APPROVED", ts=T), rv("R2", A, "CHANGES_REQUESTED", ts=T)])),
    Row("unknown", "refuse", word="unknown", pre=_single(review_mode="nonzero")),
    Row("incomplete", "refuse", word="incomplete", pre=_single(_filler(1000))),
    *[Row(f"two_logins_one_{b}", "refuse", word=b, pre=_two_with(b))
      for b in ("changes_requested", "ambiguous", "unknown", "incomplete")],
    Row("ci_red", "refuse", word="CI is red", pre=_single(ci="red")),
    Row("ci_pending", "refuse", word="CI is pending", pre=_single(ci="pending")),
    Row("ci_unknown_passes_with_warning", "pass", pre=_single(ci="unknown"),
        warn_word="could not verify CI state"),
    Row("no_colleague", "refuse", word="no colleague assigned", seed={"colleague": None}),
    Row("colleague_not_in_map", "refuse", word=UNLISTED, seed=_unlisted_seed(), agent=UNLISTED),
    Row("github_off_passes", "pass", mode="off", warn_word="GitHub integration is off"),
    Row("github_off_no_map_passes", "pass", mode="off", with_map=False,
        warn_word="GitHub integration is off"),
    Row("github_off_binding_mismatch_refuses", "refuse", mode="off",
        word="does not match", seed={"github": "pr/example-org/other-repo/9001"}),
    Row("no_anchor", "refuse", word="no github anchor", seed={"github": None}),
    Row("non_pr_anchor", "refuse", word="not a PR baton", seed={"github": "project/9001"},
        flip=False),
    Row("closed_merged", "refuse", word="is merged", seed={"status": "merged"}),
    Row("closed_cancelled", "refuse", word="is cancelled", seed={"status": "cancelled"}),
    Row("phase_fairy_with_colleague", "refuse", status=409,
        word=f"baton flip PR-9001 {COLLEAGUE}", seed={"phase": "fairy"}),
    Row("not_a_merge_seat_target", "refuse", word="not a merge-seat target",
        seed={"turn": AUTHOR}, agent=AUTHOR, to=COLLEAGUE),
    Row("target_not_a_participant", "refuse", word="is not a participant", to=STRANGER),
    Row("already_at_merge", "noop", seed={"phase": "merge", "turn": SEAT}, flip=False),
    Row("unqualified_anchor_mapped_prefix", "pass", seed={"github": "pr/9001"}),
    Row("unqualified_anchor_unmapped_prefix", "refuse", word="repo-qualified", pid="ZZ-9001",
        seed={"github": "pr/9001"}),
]
ROW_IDS = [r.id for r in ROWS]


@dataclass
class Outcome:
    kind: str                        # "pass" | "noop" | "refuse"
    status: Optional[int] = None
    message: str = ""
    ci: object = None
    approval: object = None
    warnings: object = None
    anchor: Optional[str] = None     # route: the written baton's field; direct: the ticket's
    colleague: Optional[str] = None
    pr: Optional[str] = None
    repo: Optional[str] = None
    log_note: str = ""
    raw: str = ""
    gate_logs: list = field(default_factory=list)


def _build(tmp_path, monkeypatch, row, sub):
    base = tmp_path / sub
    base.mkdir()
    world = World(base, monkeypatch, with_map=row.with_map)
    if row.mode is not None:
        world.app.config["GITHUB_INTEGRATION"] = row.mode
    if row.pre is not None:
        row.pre(world)
    world.seed(row.pid, **row.seed)
    return world


def _gate_logs(caplog):
    return [r.getMessage() for r in caplog.records
            if r.name == server_mod.logger.name and r.getMessage().startswith("advance gate:")]


def _from_route(world, row, door, caplog):
    if door == "advance":
        resp = world.advance(row.pid, to=row.to, agent=row.agent)
    else:
        resp = world.flip(row.pid, to=row.to, agent=row.agent, transition_phase="merge")
    body = resp.get_json()
    logs = _gate_logs(caplog)
    if resp.status_code >= 400:
        return Outcome("refuse", resp.status_code, body["error"], gate_logs=logs)
    raw = world.store.read_project(row.pid)
    f, _ = parse_frontmatter(raw)
    if door == "advance" and resp.status_code == 200:
        return Outcome("noop", 200, raw=raw, gate_logs=logs)
    anchor = f.get("github")
    parsed = world.gate._parse_github_anchor((anchor or "").strip().lower())
    return Outcome(
        "pass", resp.status_code, ci=body.get("ci"), approval=body.get("approval"),
        warnings=body.get("warnings"), anchor=anchor, colleague=f.get("colleague"),
        pr=parsed[2] if parsed else None, raw=raw, gate_logs=logs)


def _from_direct(world, row):
    raw = world.store.read_project(row.pid)
    fields, body = parse_frontmatter(raw)
    cfg = server_mod._login_map_cfg(world.app)
    warned = []
    refusal, ticket = world.gate.advance_gate(
        row.pid, fields, body, row.to, cfg,
        github_off=server_mod._github_off(cfg),
        off_texts={"detail": server_mod.GITHUB_OFF_DETAIL,
                   "warning": server_mod.GITHUB_OFF_WARNING,
                   "log_note": server_mod.GITHUB_OFF_LOG_NOTE},
        warn=lambda fmt, *args: warned.append(fmt % args if args else fmt))
    logs = [m for m in warned if m.startswith("advance gate:")]
    if refusal is not None:
        assert ticket is None
        return Outcome("refuse", refusal[1], refusal[0], gate_logs=logs)
    if ticket.get("noop"):
        return Outcome("noop", gate_logs=logs)
    return Outcome(
        "pass", ci=ticket["ci"], approval=ticket["approval"], warnings=ticket["warnings"],
        anchor=ticket["anchor"], colleague=ticket["colleague"], pr=ticket["pr"],
        repo=ticket["repo"], log_note=ticket.get("log_note", ""), gate_logs=logs)


def _check_literal(row, out):
    assert out.kind == row.expect, (row.id, out)
    if row.expect == "refuse":
        assert out.status == row.status, (row.id, out.status, out.message)
        assert row.word in out.message, (row.id, out.message)
    if row.expect == "pass":
        assert out.approval["state"] == "approved_current" or row.mode == "off", out
        if row.mode == "off":
            assert out.ci == {"state": "unknown", "detail": server_mod.GITHUB_OFF_DETAIL}
            assert out.approval == {"state": "unknown", "detail": server_mod.GITHUB_OFF_DETAIL}
        if row.warn_word:
            assert any(row.warn_word in w for w in out.warnings), (row.id, out.warnings)
        else:
            assert out.warnings == []
        assert out.pr == "9001"


@pytest.mark.parametrize("row", ROWS, ids=ROW_IDS)
def test_door_route_advance(tmp_path, monkeypatch, caplog, row):
    caplog.set_level(logging.WARNING)
    world = _build(tmp_path, monkeypatch, row, "adv")
    before = world.store.read_project(row.pid)
    out = _from_route(world, row, "advance", caplog)
    _check_literal(row, out)
    if row.expect == "refuse":
        assert world.store.read_project(row.pid) == before      # nothing written
    if row.expect == "pass":
        f, _ = parse_frontmatter(out.raw)
        assert f["phase"] == "merge" and f["turn"] == row.to
        if row.mode == "off":
            note = " ".join(server_mod.GITHUB_OFF_LOG_NOTE.split())
            assert note in out.raw


@pytest.mark.parametrize("row", [r for r in ROWS if r.flip], ids=[r.id for r in ROWS if r.flip])
def test_door_route_flip(tmp_path, monkeypatch, caplog, row):
    caplog.set_level(logging.WARNING)
    world = _build(tmp_path, monkeypatch, row, "flip")
    before = world.store.read_project(row.pid)
    out = _from_route(world, row, "flip", caplog)
    _check_literal(row, out)
    if row.expect == "refuse":
        assert world.store.read_project(row.pid) == before
    if row.expect == "pass":
        f, _ = parse_frontmatter(out.raw)
        assert f["phase"] == "merge" and f["turn"] == row.to
        if row.mode == "off":
            assert " ".join(server_mod.GITHUB_OFF_LOG_NOTE.split()) in out.raw


@pytest.mark.parametrize("row", ROWS, ids=ROW_IDS)
def test_door_direct_equals_the_routes(tmp_path, monkeypatch, caplog, row):
    caplog.set_level(logging.WARNING)
    w_direct = _build(tmp_path, monkeypatch, row, "direct")
    direct = _from_direct(w_direct, row)
    _check_literal(row, direct)
    if row.expect == "pass":
        assert direct.repo == row.repo
        if row.mode == "off":
            assert direct.log_note == server_mod.GITHUB_OFF_LOG_NOTE
        else:
            assert direct.log_note == ""
    caplog.clear()

    w_route = _build(tmp_path, monkeypatch, row, "route")
    route = _from_route(w_route, row, "advance", caplog)
    assert direct.kind == route.kind
    if row.expect == "refuse":      # a pass has no refusal (message, status) to compare
        assert (direct.status, direct.message) == (route.status, route.message)
    assert direct.gate_logs == route.gate_logs
    if row.expect == "pass":
        # The written baton / response agree with the ticket the direct door returned.
        assert (direct.ci, direct.approval, direct.warnings) == (route.ci, route.approval, route.warnings)
        assert (direct.anchor, direct.colleague, direct.pr) == (route.anchor, route.colleague, route.pr)
        assert " ".join(direct.log_note.split()) in route.raw if direct.log_note else True


# ---------------------------------------------------------------------------
# Door-R-only: the wrapper runs the forum's duplicate-key refusal FIRST
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("key", ["phase", "colleague", "github"])
def test_duplicated_guarded_key_refuses_first_through_the_advance_route(tmp_path, monkeypatch, key):
    world = World(tmp_path, monkeypatch)
    world.seed()
    with_dup(world, "PR-9001", key)
    before = world.store.read_project("PR-9001")
    resp = world.advance()
    assert resp.status_code == 422, resp.get_json()
    err = resp.get_json()["error"]
    assert "duplicate frontmatter key" in err and key in err
    assert world.store.read_project("PR-9001") == before
    assert world.gh.calls == []        # refused before any gh work


@pytest.mark.parametrize("key", ["phase", "colleague", "github"])
def test_the_wrapper_itself_refuses_a_duplicated_key_before_the_shared_gate(tmp_path, monkeypatch, key):
    world = World(tmp_path, monkeypatch)
    world.seed()
    with_dup(world, "PR-9001", key)
    raw = world.store.read_project("PR-9001")
    fields, body = parse_frontmatter(raw)
    refusal, ticket = server_mod._advance_gate(
        world.gate, "PR-9001", fields, body, SEAT, server_mod._login_map_cfg(world.app), raw=raw)
    assert ticket is None
    assert refusal[1] == 422 and "duplicate frontmatter key" in refusal[0] and key in refusal[0]
    assert world.gh.calls == []


# ---------------------------------------------------------------------------
# Version skew: the installed gate module may be older than the server
# ---------------------------------------------------------------------------

def _install_skewed_gate(world, monkeypatch, tmp_path, missing):
    """Point the loader at a copy of the gate module that LACKS ``missing``."""
    src = Path(world.gate.__file__).read_text()
    stub = src.replace(f"def {missing}(", f"def _removed_{missing}(")
    root = tmp_path / "skew"
    (root / "tools").mkdir(parents=True)
    (root / "forum").mkdir()
    (root / "tools" / "baton_gate.py").write_text(stub)
    monkeypatch.setattr(server_mod, "__file__", str(root / "forum" / "server.py"))
    monkeypatch.setattr(server_mod, "_BATON_GATE_MODULE_CACHE", [])


@pytest.mark.parametrize("missing", ["advance_gate", "bound_repo"])
def test_a_gate_module_without_the_shared_names_is_unavailable(tmp_path, monkeypatch, caplog, missing):
    world = World(tmp_path, monkeypatch)
    _install_skewed_gate(world, monkeypatch, tmp_path, missing)
    caplog.set_level(logging.WARNING)
    assert server_mod._load_baton_gate() is None
    older = [r for r in caplog.records if "older than the server" in r.getMessage()]
    assert len(older) == 1, [r.getMessage() for r in caplog.records]
    assert server_mod._load_baton_gate() is None      # cached: no second line
    assert len([r for r in caplog.records if "older than the server" in r.getMessage()]) == 1


@pytest.mark.parametrize("missing", ["advance_gate", "bound_repo"])
def test_skew_makes_advance_and_a_merge_seat_flip_refuse_through_the_unavailable_path(
        tmp_path, monkeypatch, missing):
    world = World(tmp_path, monkeypatch)
    world.seed()
    before = world.store.read_project("PR-9001")
    _install_skewed_gate(world, monkeypatch, tmp_path, missing)

    resp = world.advance()
    assert resp.status_code == 422, resp.get_json()
    assert "flip gate unavailable" in resp.get_json()["error"]

    resp = world.flip(to=SEAT, transition_phase="merge")
    assert resp.status_code == 422, resp.get_json()
    assert "flip gate unavailable" in resp.get_json()["error"]

    assert world.store.read_project("PR-9001") == before      # nothing written
    assert world.gh.calls == []


def test_skew_leaves_a_non_gated_flip_working(tmp_path, monkeypatch):
    world = World(tmp_path, monkeypatch)
    world.seed("pool-9001-bunch", github="project/5", colleague=None, phase="claimed",
               turn=AUTHOR)
    _install_skewed_gate(world, monkeypatch, tmp_path, "advance_gate")
    resp = world.flip("pool-9001-bunch", to=OTHER, agent=AUTHOR, reason="handing over")
    assert resp.status_code == 201, resp.get_json()
    f, _ = parse_frontmatter(world.store.read_project("pool-9001-bunch"))
    assert f["turn"] == OTHER


# ---------------------------------------------------------------------------
# Round 2: a colleague-held baton with NO anchor fails closed when the gate
# module is unavailable (the anchored branch already did)
# ---------------------------------------------------------------------------

def _make_gate_unavailable(world, monkeypatch, tmp_path, how):
    if how == "cannot_load":
        monkeypatch.setattr(server_mod, "_BATON_GATE_MODULE_CACHE", [None])
    else:
        _install_skewed_gate(world, monkeypatch, tmp_path, how)
    assert server_mod._load_baton_gate() is None


UNAVAILABLE = ["cannot_load", "advance_gate", "bound_repo"]

# (target, extra body fields): every flip a client can send at the baton whose
# target is NOT its colleague (the colleague hand-off has its own cells below).
NOANCHOR_FLIPS = [
    pytest.param(SEAT, {}, id="to-merge-seat"),
    pytest.param(SEAT, {"transition_phase": "merge"}, id="to-merge-seat-claiming-merge"),
    pytest.param(OTHER, {}, id="to-other-agent"),
    pytest.param(OTHER, {"phase": "merge"}, id="to-other-agent-phase-merge"),
    pytest.param(OTHER, {"transition_phase": "peer"}, id="to-other-agent-transition-peer"),
    pytest.param(AUTHOR, {"phase": "fairy"}, id="back-to-author-phase-fairy"),
]


@pytest.mark.parametrize("how", UNAVAILABLE)
@pytest.mark.parametrize("to,extra", NOANCHOR_FLIPS)
def test_c1_unanchored_colleague_held_flip_refuses_when_the_gate_is_unavailable(
        tmp_path, monkeypatch, how, to, extra):
    world = World(tmp_path, monkeypatch)
    world.seed(github=None)
    before = world.store.read_project("PR-9001")
    seq_before = world.allocator.current()
    _make_gate_unavailable(world, monkeypatch, tmp_path, how)

    resp = world.flip(to=to, **extra)
    assert resp.status_code == 422, resp.get_json()
    err = resp.get_json()["error"]
    assert "flip gate unavailable" in err
    assert "could not load its gate module" in err
    assert "no anchor" in err
    assert "See server logs." in err

    assert world.store.read_project("PR-9001") == before      # turn, phase, log: untouched
    assert world.allocator.current() == seq_before
    assert world.gh.calls == []


@pytest.mark.parametrize("how", UNAVAILABLE)
def test_c2_unanchored_baton_with_no_colleague_still_flips_without_the_module(
        tmp_path, monkeypatch, how):
    world = World(tmp_path, monkeypatch)
    world.seed(github=None, colleague=None, phase="claimed", turn=AUTHOR)
    _make_gate_unavailable(world, monkeypatch, tmp_path, how)

    resp = world.flip(to=OTHER, agent=AUTHOR, reason="handing over")
    assert resp.status_code == 201, resp.get_json()
    f, _ = world.fields()
    assert f["turn"] == OTHER


def test_c3_the_same_unanchored_flip_is_not_refused_as_unavailable_with_the_module(
        tmp_path, monkeypatch):
    # Control for C1: with the module loaded, the back-to-author flip of the very
    # same baton (a row C1 refuses) goes through, so C1's 422 comes from the
    # unavailable branch and from nothing else.
    world = World(tmp_path, monkeypatch)
    world.seed(github=None)
    resp = world.flip(to=AUTHOR, phase="fairy")
    assert resp.status_code == 201, resp.get_json()
    f, _ = world.fields()
    assert f["turn"] == AUTHOR


@pytest.mark.parametrize("how", UNAVAILABLE)
@pytest.mark.parametrize("target", [COLLEAGUE, "  " + COLLEAGUE.upper() + " "], ids=["exact", "padded-upper"])
def test_the_author_to_colleague_handoff_proceeds_without_the_module(tmp_path, monkeypatch, how, target):
    # The flip whose target IS the baton's colleague is never a maintainer flip,
    # so it does not need the module: decided from the fields alone.
    world = World(tmp_path, monkeypatch)
    world.seed(github=None, phase="fairy", turn=AUTHOR)
    _make_gate_unavailable(world, monkeypatch, tmp_path, how)

    resp = world.flip(to=target, agent=AUTHOR, reason="ready for review")
    assert resp.status_code == 201, resp.get_json()
    f, _ = world.fields()
    assert f["turn"] == COLLEAGUE


@pytest.mark.parametrize("how", UNAVAILABLE)
def test_c4_an_anchored_baton_still_refuses_through_the_anchored_text(tmp_path, monkeypatch, how):
    world = World(tmp_path, monkeypatch)
    world.seed()
    before = world.store.read_project("PR-9001")
    _make_gate_unavailable(world, monkeypatch, tmp_path, how)
    resp = world.flip(to=OTHER)
    assert resp.status_code == 422, resp.get_json()
    err = resp.get_json()["error"]
    assert "refusing to flip a PR-anchored baton" in err
    assert world.store.read_project("PR-9001") == before


# ---------------------------------------------------------------------------
# Round 3: the advisory log lines, pinned by their literal text
#
# The grid above compares the route's log lines with the direct call's, so a
# change that drops a line on both sides leaves it green. These cells assert the
# rendered text itself, through each door.
# ---------------------------------------------------------------------------

GITHUB_OFF_ADVISORY = "advance gate: GitHub integration is off -- advancing PR-9001 without reading CI or approval"
CI_UNKNOWN_ADVISORY_PREFIX = "advance gate: could not verify CI state for PR #9001 ("
CI_UNKNOWN_ADVISORY_SUFFIX = ") -- proceeding anyway"


def _row(row_id):
    return next(r for r in ROWS if r.id == row_id)


def _literal_ci_unknown_line(detail):
    return f"{CI_UNKNOWN_ADVISORY_PREFIX}{detail}{CI_UNKNOWN_ADVISORY_SUFFIX}"


def test_route_logs_the_literal_ci_unknown_advisory(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    row = _row("ci_unknown_passes_with_warning")
    world = _build(tmp_path, monkeypatch, row, "adv")
    out = _from_route(world, row, "advance", caplog)
    assert out.kind == "pass"
    detail = out.ci["detail"]
    assert out.ci["state"] == "unknown" and detail
    assert out.gate_logs == [_literal_ci_unknown_line(detail)]
    # the line is a WARNING on the forum's own logger
    recs = [r for r in caplog.records if r.getMessage().startswith("advance gate:")]
    assert [r.levelno for r in recs] == [logging.WARNING]
    assert recs[0].name == server_mod.logger.name


def test_direct_call_passes_the_literal_ci_unknown_advisory_to_warn(tmp_path, monkeypatch):
    row = _row("ci_unknown_passes_with_warning")
    world = _build(tmp_path, monkeypatch, row, "direct")
    out = _from_direct(world, row)
    assert out.kind == "pass"
    detail = out.ci["detail"]
    assert out.ci["state"] == "unknown" and detail
    assert out.gate_logs == [_literal_ci_unknown_line(detail)]


def test_route_logs_the_literal_github_off_advisory(tmp_path, monkeypatch, caplog):
    caplog.set_level(logging.WARNING)
    row = _row("github_off_passes")
    world = _build(tmp_path, monkeypatch, row, "adv")
    out = _from_route(world, row, "advance", caplog)
    assert out.kind == "pass"
    assert out.gate_logs == [GITHUB_OFF_ADVISORY]
    recs = [r for r in caplog.records if r.getMessage().startswith("advance gate:")]
    assert [r.levelno for r in recs] == [logging.WARNING]
    assert recs[0].name == server_mod.logger.name


def test_direct_call_passes_the_literal_github_off_advisory_to_warn(tmp_path, monkeypatch):
    row = _row("github_off_passes")
    world = _build(tmp_path, monkeypatch, row, "direct")
    out = _from_direct(world, row)
    assert out.kind == "pass"
    assert out.gate_logs == [GITHUB_OFF_ADVISORY]


@pytest.mark.parametrize("row_id", ["approved_current", "ci_red"])
def test_no_advisory_line_on_a_clean_pass_or_a_refusal(tmp_path, monkeypatch, caplog, row_id):
    # Control: the advisory lines above are specific to their branches.
    caplog.set_level(logging.WARNING)
    row = _row(row_id)
    assert _from_route(_build(tmp_path, monkeypatch, row, "adv"), row, "advance", caplog).gate_logs == []
    assert _from_direct(_build(tmp_path, monkeypatch, row, "direct"), row).gate_logs == []


# ---------------------------------------------------------------------------
# Round 3: an unanchored BUNCH baton that names a colleague
#
# While the gate module is unavailable, the no-anchor refusal covers ANY
# unanchored baton that names a colleague, PR-shaped or not. Pin it, with the
# module-available and colleague-target controls.
# ---------------------------------------------------------------------------

BUNCH = "pool-9001-bunch"


def _seed_bunch(world):
    world.seed(BUNCH, github=None, colleague=COLLEAGUE, phase="claimed", turn=AUTHOR)


@pytest.mark.parametrize("how", ["cannot_load", "advance_gate", "bound_repo"])
def test_b1_unanchored_bunch_with_a_colleague_refuses_a_non_colleague_flip_without_the_module(
        tmp_path, monkeypatch, how):
    world = World(tmp_path, monkeypatch)
    _seed_bunch(world)
    before = world.store.read_project(BUNCH)
    seq_before = world.allocator.current()
    _make_gate_unavailable(world, monkeypatch, tmp_path, how)

    resp = world.flip(BUNCH, to=OTHER, agent=AUTHOR, reason="handing over")
    assert resp.status_code == 422, resp.get_json()
    err = resp.get_json()["error"]
    assert "flip gate unavailable" in err
    assert "could not load its gate module" in err
    assert "no anchor" in err
    assert "See server logs." in err
    assert world.store.read_project(BUNCH) == before
    assert world.allocator.current() == seq_before
    assert world.gh.calls == []


def test_b2_the_same_bunch_flip_proceeds_with_the_module(tmp_path, monkeypatch):
    # Control for B1: today (module available) the gate does not classify a
    # non-PR id as a PR baton, so the flip is a plain hand-over.
    world = World(tmp_path, monkeypatch)
    _seed_bunch(world)
    resp = world.flip(BUNCH, to=OTHER, agent=AUTHOR, reason="handing over")
    assert resp.status_code == 201, resp.get_json()
    f, _ = world.fields(BUNCH)
    assert f["turn"] == OTHER
    assert world.gh.calls == []


@pytest.mark.parametrize("how", ["cannot_load", "advance_gate", "bound_repo"])
def test_b3_the_same_bunch_flip_to_the_colleague_proceeds_without_the_module(
        tmp_path, monkeypatch, how):
    world = World(tmp_path, monkeypatch)
    _seed_bunch(world)
    _make_gate_unavailable(world, monkeypatch, tmp_path, how)

    resp = world.flip(BUNCH, to=COLLEAGUE, agent=AUTHOR, reason="handing over")
    assert resp.status_code == 201, resp.get_json()
    f, _ = world.fields(BUNCH)
    assert f["turn"] == COLLEAGUE
