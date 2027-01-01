"""C0 for engram-agents/engram#5025: ONE agent-defined prefix gives the SAME answer
at every server consumer of the repos table.

Written BEFORE the implementation (contract-first). The consumers driven here,
all against ONE fixture (an admin map with `allowed_orgs` + `row_writers`, and one
agent row `AGENT-PR -> example-org/agent-repo` in `baton-repos.d/`):

  init (unqualified `pr/<N>` qualified from the table, qualified anchor bound)
  anchor write (`POST .../anchor`)
  advance with GitHub ON
  advance with GitHub OFF
  close (`POST .../status` merged)

For each: the row's repo is accepted, a different repo is refused, and with the
row absent the same request is refused. (The unit cells of the loader itself are
in tests/test_baton_agent_repo_rows_5025.py.)

Identities and repos are SYNTHETIC.
"""

import itertools
import json
import os
import types

import pytest

from forum.tests.test_baton_advance_api import (
    AUTHOR,
    COLLEAGUE,
    MAP,
    SENTINEL,
    World,
)

FLAGS_APPEND = 0x80020   # measured on the real host: append bit set
FLAGS_PLAIN = 0x80000    # append bit clear
UID_A = 40001
PREFIX = "AGENT-PR"
AGENT_REPO = "example-org/agent-repo"
WRONG_REPO = "example-org/wrong-repo"
AUTHOR_LOGIN = "example-gh-author"


@pytest.fixture
def world(tmp_path, monkeypatch):
    w = World(tmp_path, monkeypatch)
    data = json.loads(json.dumps(MAP))
    data["allowed_orgs"] = ["example-org"]
    data["row_writers"] = {"agent-a": UID_A}
    w.map_path.write_text(json.dumps(data))
    rows = w.map_path.parent / "baton-repos.d"
    rows.mkdir()
    os.chmod(rows, 0o755)
    w.rows_file = rows / "agent-a.jsonl"
    w.rows_file.write_text(json.dumps(
        {"prefix": PREFIX, "repo": AGENT_REPO, "added_at": "2026-12-01T00:00:00Z"}) + "\n")
    os.chmod(w.rows_file, 0o644)
    ino = os.stat(w.rows_file).st_ino

    def fstat(fd):
        st = os.fstat(fd)
        uid = UID_A if st.st_ino == ino else st.st_uid
        return types.SimpleNamespace(st_mode=st.st_mode, st_uid=uid, st_size=st.st_size,
                                     st_ino=st.st_ino)

    def flags(fd):
        return FLAGS_APPEND if os.fstat(fd).st_ino == ino else FLAGS_PLAIN

    monkeypatch.setattr(w.gate, "_row_fd_fstat", fstat)
    monkeypatch.setattr(w.gate, "_row_fd_flags", flags)
    w.monkeypatch = monkeypatch
    w.numbers = itertools.count(70)
    return w


def drop_row(world):
    world.rows_file.write_text("")


def anchor_for(repo, n):
    return f"pr/{repo}/{n}" if repo else f"pr/{n}"


# -- the consumers: each returns the HTTP status of one attempt --------------

def c_init(world, repo):
    n = next(world.numbers)
    pid = f"{PREFIX}-{n}"
    world.monkeypatch.setattr(world.gate, "_pr_identity",
                              lambda number, r: ("exists", AUTHOR_LOGIN), raising=False)
    body = {"agent": AUTHOR, "project_id": pid, "title": "t", "status": "in-progress",
            "turn": AUTHOR, "turn_reason": "r", "participants": [AUTHOR, COLLEAGUE, SENTINEL],
            "colleague": COLLEAGUE, "author": AUTHOR, "github": anchor_for(repo, n)}
    return world.client.post("/api/projects", json=body).status_code


def c_anchor(world, repo):
    n = next(world.numbers)
    pid = f"{PREFIX}-{n}"
    world.seed(pid, phase="fairy", github=None)
    return world.client.post(f"/api/projects/{pid}/anchor",
                             json={"agent": AUTHOR, "github": anchor_for(repo, n)}).status_code


def c_advance_on(world, repo):
    n = next(world.numbers)
    pid = f"{PREFIX}-{n}"
    world.seed(pid, github=anchor_for(repo, n))
    return world.advance(pid).status_code


def c_advance_off(world, repo):
    world.app.config["GITHUB_INTEGRATION"] = "off"
    n = next(world.numbers)
    pid = f"{PREFIX}-{n}"
    world.seed(pid, github=anchor_for(repo, n))
    try:
        return world.advance(pid).status_code
    finally:
        world.app.config["GITHUB_INTEGRATION"] = None


def c_close(world, repo):
    n = next(world.numbers)
    pid = f"{PREFIX}-{n}"
    world.seed(pid, github=anchor_for(repo, n))
    return world.client.post(
        f"/api/projects/{pid}/status",
        json={"agent": COLLEAGUE, "new_status": "merged", "reason": "done"}).status_code


CONSUMERS = [c_init, c_anchor, c_advance_on, c_advance_off, c_close]
IDS = [c.__name__ for c in CONSUMERS]
# With NO row for the prefix, today's server (documented in
# `_anchor_write_binding_refusal`) accepts a QUALIFIED anchor with the right number at
# the two WRITE sites (init, POST /anchor) and refuses it at the three that must
# know the repo (advance ON/OFF, close merged). The agent row must change nothing
# about that shape except for the prefix it defines.
ACCEPTS_QUALIFIED_WITHOUT_ROW = {c_init, c_anchor}


@pytest.mark.parametrize("consumer", CONSUMERS, ids=IDS)
def test_row_repo_is_accepted(world, consumer):
    assert consumer(world, AGENT_REPO) in (200, 201)


@pytest.mark.parametrize("consumer", CONSUMERS, ids=IDS)
def test_a_different_repo_for_the_same_prefix_is_refused(world, consumer):
    assert consumer(world, WRONG_REPO) == 422


@pytest.mark.parametrize("consumer", CONSUMERS, ids=IDS)
def test_without_the_row_each_consumer_gives_its_pre_row_answer(world, consumer):
    drop_row(world)
    got = consumer(world, AGENT_REPO)
    if consumer in ACCEPTS_QUALIFIED_WITHOUT_ROW:
        assert got in (200, 201)
        assert consumer(world, WRONG_REPO) in (200, 201)     # nothing to check a repo against
    else:
        assert got == 422


@pytest.mark.parametrize("consumer", [c_init, c_advance_on, c_advance_off], ids=lambda c: c.__name__)
def test_unqualified_anchor_is_qualified_from_the_agent_row(world, consumer):
    assert consumer(world, None) in (200, 201)
    drop_row(world)
    assert consumer(world, None) == 422


def test_all_consumers_agree_on_one_fixture(world):
    """The cell itself: one prefix, one table, five consumers, one answer."""
    answers = {c.__name__: (c(world, AGENT_REPO) in (200, 201), c(world, WRONG_REPO) == 422)
               for c in CONSUMERS}
    assert set(answers.values()) == {(True, True)}, answers


def test_a_conflicted_prefix_is_refused_by_every_consumer(world, monkeypatch):
    # a second file (a second agent uid) names the same prefix at a different repo
    data = json.loads(world.map_path.read_text())
    data["row_writers"]["agent-b"] = UID_A + 1
    world.map_path.write_text(json.dumps(data))
    second = world.rows_file.parent / "agent-b.jsonl"
    second.write_text(json.dumps(
        {"prefix": PREFIX, "repo": WRONG_REPO, "added_at": "2026-12-02T00:00:00Z"}) + "\n")
    os.chmod(second, 0o644)
    ino_b = os.stat(second).st_ino
    inner_fstat, inner_flags = world.gate._row_fd_fstat, world.gate._row_fd_flags

    def fstat(fd):
        st = inner_fstat(fd)
        if st.st_ino == ino_b:
            st.st_uid = UID_A + 1
        return st

    monkeypatch.setattr(world.gate, "_row_fd_fstat", fstat)
    monkeypatch.setattr(world.gate, "_row_fd_flags",
                        lambda fd: FLAGS_APPEND if os.fstat(fd).st_ino == ino_b else inner_flags(fd))
    for c in CONSUMERS:
        # a conflicted prefix has NO effective row: every consumer gives its no-row answer
        no_row_ok = c in ACCEPTS_QUALIFIED_WITHOUT_ROW
        assert (c(world, AGENT_REPO) in (200, 201)) is no_row_ok, c.__name__
    for c in (c_init, c_advance_on, c_advance_off):
        assert c(world, None) == 422, c.__name__             # nothing to qualify a bare pr/<N> from
