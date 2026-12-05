"""Tests for tools/repo_watch.py -- the dispatch, and the ``outside`` list of what outside accounts wrote.

Contract (each cell written before the implementation and red against the absent module):

  C1  --repos: one owner/name per line, comments and blanks ignored; missing, empty or
      malformed is a usage error (exit 2).
  C2  Team = organization members (all pages) plus --also-team, compared case-insensitively,
      never author_association. A failed, empty or partial member read is refused (exit 3,
      no report, cursor untouched).
  C3  Each repository starts at its own entry in the cursor file; --lookback-days overrides; a
      listed repository with neither is a usage error; a cursor file that cannot be parsed is
      refused, never reset.
  C4  Every source is read: issues, pull requests, issue comments, review comments, reviews,
      commit comments, discussions, discussion comments, replies.
  C5  Every page is read, following the Link header's next URL on the API host only, and a list
      of more than one page is read twice; a response of the wrong shape is an error, never zero
      items.
  C6  An unreadable source is printed as ERROR (never as a count), the others are still
      reported, exit 3, cursor unmoved. Discussions turned off is not an error.
  C7  Per repository and source "read N, outside M"; ghost authors are outside; bots apart.
  C8  Outsider text is one cleaned line of at most 160 characters.
  C9  An entry moves only after the report was written, atomically, to the earlier of the run's
      now and GitHub's time, minus 600 s, and never past a window that began after it.
  C10 Only GET REST calls and GraphQL queries.
  C11 GitHub's time comes from the Date header; without it the run is refused.
  C12 --report, --cursor, --repos and --also-team name distinct files.
  C13 A request that fails with HTTP 500, 502, 503 or 504 is tried up to 4 times, waiting 2, 5
      and 15 seconds; nothing else is retried; the last failure names the number of attempts.

DISPATCH
  D1  A missing or unknown subcommand is exit 2.
  D2  ``triage`` forwards its arguments unchanged to the triage report and returns its exit code.
      (The report's own behaviour is in test_repo_watch_triage.py.)
  D3  --help names both subcommands with an example and the exit codes; each subcommand's --help
      works.
  D4  The triage report lives in a private sibling file with no command line of its own, loaded
      in the source tree and in a flat tools/ directory.

No test touches the network: every test patches the ``_gh`` seam (or the triage module's ``_api``),
and an autouse fixture makes the real subprocess.run raise unless a test replaces it.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import subprocess
import sys
import unicodedata
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

_TOOL = Path(__file__).resolve().parent.parent / "src" / "engram" / "tools" / "repo_watch.py"
_MODNAME = "_repo_watch_under_test"
_REAL_RUN = subprocess.run


def _load():
    """Load the tool by file path: a rank-0 sys.path insert would outrank src/ packages."""
    spec = importlib.util.spec_from_file_location(_MODNAME, _TOOL)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[_MODNAME] = mod  # before exec_module: dataclasses resolve their module here
    spec.loader.exec_module(mod)
    return mod


repo_watch = _load()

ORG = "acme"
R1 = "acme/one"
R2 = "acme/two"
NOW_S = "2026-11-14T12:00:00Z"
NOW = datetime(2026, 11, 14, 12, 0, 0, tzinfo=timezone.utc)
CURSOR_S = "2026-11-10T00:00:00Z"
IN = "2026-11-12T08:00:00Z"
IN2 = "2026-11-13T08:00:00Z"
OLD = "2026-11-01T00:00:00Z"
NEW_CURSOR = "2026-11-14T11:50:00Z"

REST_SOURCES = ("issues", "pull requests", "issue comments", "review comments", "reviews",
                "commit comments")
GQL_SOURCES = ("discussions", "discussion comments", "discussion replies")
SOURCES = REST_SOURCES + GQL_SOURCES


# ───────────────────────────── fixtures ─────────────────────────────

_serial = [0]


def _url(kind):
    _serial[0] += 1
    return f"https://github.com/{R1}/{kind}/{_serial[0]}"


def user(login, type_="User"):
    return None if login is None else {"login": login, "type": type_}


def issue(login="stranger", created=IN, updated=None, pr=False, title="a title", type_="User",
          assoc="NONE"):
    out = {"html_url": _url("issues"), "user": user(login, type_), "created_at": created,
           "updated_at": updated or created, "title": title, "body": "issue body",
           "author_association": assoc}
    if pr:
        out["pull_request"] = {"url": "x"}
    return out


def comment(login="stranger", created=IN, updated=None, body="a comment", type_="User",
            assoc="NONE"):
    return {"html_url": _url("comment"), "user": user(login, type_), "created_at": created,
            "updated_at": updated or created, "body": body, "author_association": assoc}


def pull(number, updated=IN, created=OLD):
    return {"number": number, "updated_at": updated, "created_at": created,
            "html_url": _url("pull"), "user": user("teamer")}


def review(login="stranger", submitted=IN, state="COMMENTED", body="a review", type_="User"):
    out = {"html_url": _url("review"), "user": user(login, type_), "state": state, "body": body}
    if submitted is not None:
        out["submitted_at"] = submitted
    return out


def cursors(**extra):
    """A cursor file body: both fixture repositories at CURSOR_S unless overridden."""
    return json.dumps({"repos": {R1: CURSOR_S, R2: CURSOR_S, **extra}})


API = "https://api.github.com/"


def raw_page(body, date="Sat, 14 Nov 2026 12:00:00 GMT", link=None):
    """What ``gh api -i`` prints: status line, headers, blank line, body (given as text)."""
    head = "HTTP/2.0 200 OK\nContent-Type: application/json\n"
    if date is not None:
        head += f"Date: {date}\n"
    if link is not None:
        head += f"Link: {link}\n"
    return head + "\n" + body


def http(body, date="Sat, 14 Nov 2026 12:00:00 GMT", link=None):
    return raw_page(json.dumps(body), date, link)


def next_link(url):
    return f'<{url}>; rel="next", <{API}last?page=9>; rel="last"'


def numbered(path, pages, number):
    """Page ``number`` of ``pages`` as GitHub serves it."""
    link = next_link(f"{API}{path}?page={number + 1}") if number < len(pages) else None
    return http(pages[number - 1], link=link)


def transient(status=502):
    return repo_watch.ServerError(f"api: gh exited 1: gh: Server Error (HTTP {status})")


def http_date(value):
    return datetime.strptime(value, "%Y-%m-%dT%H:%M:%SZ").strftime("%a, %d %b %Y %H:%M:%S GMT")


def author(login, typename="User"):
    return None if login is None else {"login": login, "__typename": typename}


def conn(nodes, cursor=None):
    return {"pageInfo": {"hasNextPage": cursor is not None, "endCursor": cursor or "end"},
            "nodes": list(nodes)}


def reply(login="stranger", created=IN, edited=None, body="a reply", typename="User"):
    return {"url": _url("reply"), "author": author(login, typename), "createdAt": created,
            "lastEditedAt": edited, "body": body}


def dcomment(login="stranger", created=IN, edited=None, body="a d-comment", replies=None,
             ident=None, typename="User"):
    out = reply(login, created, edited, body, typename)
    out["url"] = _url("dcomment")
    out["id"] = ident or out["url"]
    out["replies"] = replies if replies is not None else conn([])
    return out


def discussion(login="stranger", created=IN, title="a discussion", comments=None, ident=None):
    url = _url("discussions")
    return {"id": ident or url, "url": url, "author": author(login), "createdAt": created,
            "title": title, "comments": comments if comments is not None else conn([])}


def outside_error(message):
    return repo_watch.IntegrityError(message)


class FakeGH:
    """Stands in for repo_watch._gh and RECORDS every argv."""

    def __init__(self, members=("Alice", "Watcher"), me="watcher"):
        self.member_pages = [[{"login": m} for m in members]]
        self.me = me
        self.date = http_date(NOW_S)
        self.sequence = {}       # path -> raw stdouts or exceptions, consumed one per call
        self.gql_sequence = {}   # operation name -> exceptions raised before it answers
        self.lists = {}          # path -> list of pages (each a list)
        self.pulls = {}          # repo -> list of pages
        self.raw = {}            # path -> raw stdout
        self.fail = {}           # path -> message
        self.discussions = {}    # repo -> {after_or_None: connection}
        self.disabled = set()
        self.dcomments = {}      # (discussion id, after) -> connection
        self.replies = {}        # (comment id, after) -> connection
        self.gql_override = {}   # operation name -> raw stdout, or Exception
        self.calls = []

    def add(self, repo, tail, *pages):
        self.lists[f"repos/{repo}/{tail}"] = [list(p) for p in pages]

    def __call__(self, argv):
        argv = list(argv)
        self.calls.append(argv)
        assert argv[0] == "api", argv
        if argv[1] == "graphql":
            return self._graphql(argv)
        assert argv[1:3] == ["-X", "GET"], argv
        path, _, query = argv[3].removeprefix(API).partition("?")
        followed = argv[3].startswith(API)
        rest = argv[4:]
        assert "--paginate" not in rest, "pages are fetched one request at a time"
        params = dict(rest[i + 1].split("=", 1) for i, a in enumerate(rest) if a == "-f")
        if self.sequence.get(path):
            value = self.sequence[path].pop(0)
            if isinstance(value, Exception):
                raise value
            return value
        if path in self.fail:
            raise outside_error(f"{path}: {self.fail[path]}")
        if path in self.raw:
            return self.raw[path]
        if path == "user":
            assert "-i" in rest, "GitHub's time is read from the headers of this call"
            return http({"login": self.me}, self.date)
        parts = path.split("/")
        repo = "/".join(parts[1:3])
        if path == f"repos/{repo}/pulls":
            assert params["state"] == "all" and params["sort"] == "updated"
            assert params["direction"] == "desc"
            pages = self.pulls.get(repo, [])
            n = int(params["page"])
            return json.dumps(pages[n - 1] if n <= len(pages) else [])
        assert "-i" in rest, f"list endpoint without its headers: {path}"
        if followed:
            assert not params, "a next URL is followed as it stands"
            number = int(query.removeprefix("page="))
        else:
            assert params["per_page"] == "100"
            number = 1
        pages = self.member_pages if path == f"orgs/{ORG}/members" else self.lists.get(path, [[]])
        return numbered(path, pages, number)

    def _graphql(self, argv):
        pairs = dict(argv[i + 1].split("=", 1) for i, a in enumerate(argv) if a == "-f")
        query = pairs.pop("query")
        op = query.split()[1].split("(")[0].split("{")[0]
        if self.gql_sequence.get(op):
            raise self.gql_sequence[op].pop(0)
        if op in self.gql_override:
            value = self.gql_override[op]
            if isinstance(value, Exception):
                raise value
            return value
        after = pairs.get("after")
        if op == "Discussions":
            repo = f"{pairs['owner']}/{pairs['name']}"
            if repo in self.disabled:
                return json.dumps({"data": {"repository": {
                    "hasDiscussionsEnabled": False, "discussions": conn([])}}})
            page = self.discussions.get(repo, {None: conn([])})[after]
            return json.dumps({"data": {"repository": {
                "hasDiscussionsEnabled": True, "discussions": page}}})
        if op == "DiscussionComments":
            return json.dumps({"data": {"node": {"comments": self.dcomments[(pairs["id"], after)]}}})
        assert op == "Replies", op
        return json.dumps({"data": {"node": {"replies": self.replies[(pairs["id"], after)]}}})

    def paths(self):
        return [c[3].removeprefix(API).partition("?")[0] for c in self.calls if c[1] != "graphql"]


WAITS = []


@pytest.fixture(autouse=True)
def _no_sleeping(monkeypatch):
    WAITS.clear()
    monkeypatch.setattr(repo_watch, "_sleep", WAITS.append, raising=False)


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def boom(*a, **k):
        raise AssertionError(f"network/subprocess touched: {a}")
    monkeypatch.setattr(repo_watch.subprocess, "run", boom)


class Run:
    def __init__(self, tmp_path, monkeypatch, capsys):
        self.tmp = tmp_path
        self.monkeypatch = monkeypatch
        self.capsys = capsys
        self.gh = FakeGH()
        self.repos = tmp_path / "repos.txt"
        self.repos.write_text(R1 + "\n", encoding="utf-8")
        self.cursor = tmp_path / "cursor.json"
        self.cursor.write_text(cursors(), encoding="utf-8")
        self.report = tmp_path / "report.txt"
        self.out = self.err = ""

    def __call__(self, *extra):
        self.monkeypatch.setattr(repo_watch, "_gh", self.gh)
        argv = ["outside", "--repos", str(self.repos), "--org", ORG, "--cursor", str(self.cursor),
                "--report", str(self.report), "--now", NOW_S, *extra]
        rc = repo_watch.main(argv)
        captured = self.capsys.readouterr()
        self.out, self.err = captured.out, captured.err
        return rc

    def text(self):
        return self.report.read_text(encoding="utf-8")

    def line(self, prefix):
        hits = [ln for ln in self.text().splitlines() if ln.startswith(prefix)]
        assert len(hits) == 1, (prefix, hits, self.text())
        return hits[0]

    def count(self, source, repo=R1):
        return self.line(f"{repo} {source}: ")

    def section(self, name):
        body = self.text().split(f"== {name} ==\n", 1)[1]
        return body.split("\n== ", 1)[0]

    def entries(self):
        return json.loads(self.cursor.read_text(encoding="utf-8"))["repos"]

    def cursor_value(self, repo=R1):
        return self.entries()[repo]

    def refused(self, rc):
        assert rc == 3, (rc, self.err)
        assert self.err.startswith("ERROR:"), self.err
        assert self.out == ""
        assert not self.report.exists()


@pytest.fixture
def run(tmp_path, monkeypatch, capsys):
    return Run(tmp_path, monkeypatch, capsys)


def usage(run, *extra):
    with pytest.raises(SystemExit) as exc:
        run(*extra)
    assert exc.value.code == 2
    assert not run.report.exists()
    assert run.gh.calls == []


# ───────────────────────────── C1 repositories file ─────────────────────────────

def test_repos_comments_and_blanks_ignored(run):
    run.repos.write_text(f"# watched\n\n{R1}\n  {R2}  # trailing\n", encoding="utf-8")
    assert run() == 0
    assert "read 0, outside 0" in run.count("issues", R1)
    assert "read 0, outside 0" in run.count("issues", R2)


def test_repos_missing_file_is_usage_error(run):
    run.repos.unlink()
    usage(run)


@pytest.mark.parametrize("content", ["", "# only a comment\n\n", "noslash\n", "a/b/c\n",
                                     "a/b extra\n", "a/..\n", f"{R1}\nbad line\n",
                                     "a/b?x=1\n"])
def test_repos_empty_or_malformed_is_usage_error(run, content):
    run.repos.write_text(content, encoding="utf-8")
    usage(run)


def test_also_team_missing_or_malformed_is_usage_error(run):
    usage(run, "--also-team", str(run.tmp / "nope"))
    bad = run.tmp / "team.txt"
    bad.write_text("two words\n", encoding="utf-8")
    usage(run, "--also-team", str(bad))


@pytest.mark.parametrize("extra", [("--lookback-days", "0"), ("--lookback-days", "x"),
                                   ("--lookback-days", "99999999999")])
def test_bad_lookback_is_usage_error(run, extra):
    usage(run, *extra)


def test_bad_org_is_usage_error(run):
    usage(run, "--org", "a/b")


# ───────────────────────────── C2 the team ─────────────────────────────

def test_member_read_failure_refused(run):
    run.gh.fail[f"orgs/{ORG}/members"] = "gh exited 1: HTTP 403"
    run.refused(run())
    assert run.cursor_value() == CURSOR_S


def test_member_list_empty_refused(run):
    run.gh.member_pages = [[]]
    run.refused(run())
    assert run.cursor_value() == CURSOR_S


def test_member_list_without_own_account_refused_even_if_also_team_has_it(run):
    run.gh.member_pages = [[{"login": "Alice"}]]
    extra = run.tmp / "team.txt"
    extra.write_text("watcher\n", encoding="utf-8")
    run.refused(run("--also-team", str(extra)))
    assert run.cursor_value() == CURSOR_S


@pytest.mark.parametrize("path,raw", [
    (f"orgs/{ORG}/members", raw_page('{"message": "x"}')),
    (f"orgs/{ORG}/members", ""),
    (f"orgs/{ORG}/members", "[]"),
    (f"orgs/{ORG}/members", raw_page('[{"nologin": 1}]')),
    ("user", http([])),
    ("user", "HTTP/2.0 200 OK\nDate: Sat, 14 Nov 2026 12:00:00 GMT\n\nnot json"),
])
def test_member_or_user_wrong_shape_refused(run, path, raw):
    run.gh.raw[path] = raw
    run.refused(run())
    assert run.cursor_value() == CURSOR_S


def test_user_read_failure_refused(run):
    run.gh.fail["user"] = "gh exited 1"
    run.refused(run())


def test_members_all_pages_and_case_insensitive_and_association_ignored(run):
    run.gh.member_pages = [[{"login": "Watcher"}], [{"login": "PageTwo"}]]
    extra = run.tmp / "team.txt"
    extra.write_text("# friends\n\nHelper-Acct  # note\n", encoding="utf-8")
    run.gh.add(R1, "issues/comments", [
        comment("WATCHER"), comment("pagetwo"), comment("helper-acct"),
        comment("collab", assoc="COLLABORATOR"), comment("claims-member", assoc="MEMBER"),
        comment("pagetwo2")])
    assert run("--also-team", str(extra)) == 0
    assert "read 6, outside 3" in run.count("issue comments")
    outside = run.section("OUTSIDE ITEMS")
    for login in ("collab", "claims-member", "pagetwo2"):
        assert f"| {login} |" in outside
    for login in ("WATCHER", "pagetwo |", "helper-acct"):
        assert f"| {login}" not in outside


# ───────────────────────────── C3 the start time ─────────────────────────────

def since_sent(run, repo):
    call = next(c for c in run.gh.calls if c[3:4] == [f"repos/{repo}/issues/comments"])
    return next(a for a in call if a.startswith("since="))[len("since="):]


def two_repos(run):
    run.repos.write_text(f"{R1}\n{R2}\n", encoding="utf-8")


def test_each_repository_starts_at_its_own_entry(run):
    two_repos(run)
    run.cursor.write_text(cursors(**{R2: "2026-11-13T00:00:00Z"}), encoding="utf-8")
    run.gh.add(R1, "comments", [comment(created=IN, body="listed for one")])
    run.gh.add(R2, "comments", [comment(created=IN, body="before the window of two")])
    assert run() == 0
    assert since_sent(run, R1) == CURSOR_S and since_sent(run, R2) == "2026-11-13T00:00:00Z"
    assert run.line(f"{R1} window start: ") == f"{R1} window start: {CURSOR_S}"
    assert run.line(f"{R2} window start: ") == f"{R2} window start: 2026-11-13T00:00:00Z"
    assert "listed for one" in run.text() and "before the window of two" not in run.text()
    assert run.entries() == {R1: NEW_CURSOR, R2: NEW_CURSOR}


def test_lookback_overrides_cursor(run):
    assert run("--lookback-days", "30") == 0
    assert run.line(f"{R1} window start: ").endswith("2026-10-15T12:00:00Z")


def test_listed_repository_without_an_entry_is_a_usage_error_naming_it(run):
    two_repos(run)
    body = json.dumps({"repos": {R1: CURSOR_S}})
    run.cursor.write_text(body, encoding="utf-8")
    usage(run)
    assert run.cursor.read_text(encoding="utf-8") == body


def test_usage_error_for_a_missing_entry_names_the_repository(run):
    two_repos(run)
    run.cursor.write_text(json.dumps({"repos": {R1: CURSOR_S}}), encoding="utf-8")
    run.monkeypatch.setattr(repo_watch, "_gh", run.gh)
    with pytest.raises(SystemExit):
        repo_watch.main(["outside", "--repos", str(run.repos), "--org", ORG, "--cursor",
                         str(run.cursor), "--report", str(run.report)])
    err = run.capsys.readouterr().err
    assert R2 in err and R1 not in err.split("error:", 1)[1]


def test_new_repository_with_lookback_gets_an_entry_and_others_are_kept(run):
    two_repos(run)
    run.cursor.write_text(json.dumps({"repos": {R1: "2026-11-13T00:00:00Z",
                                                "else/where": OLD}}), encoding="utf-8")
    assert run("--lookback-days", "4") == 0
    assert run.entries() == {R1: NEW_CURSOR, R2: NEW_CURSOR, "else/where": OLD}


def test_entries_match_repositories_without_regard_to_case(run):
    run.cursor.write_text(json.dumps({"repos": {"ACME/One": CURSOR_S}}), encoding="utf-8")
    assert run() == 0
    assert since_sent(run, R1) == CURSOR_S
    assert run.entries() == {"ACME/One": NEW_CURSOR}


def test_no_cursor_and_no_lookback_is_usage_error(run):
    run.cursor.unlink()
    usage(run)


def test_no_cursor_with_lookback_creates_it(run):
    run.cursor.unlink()
    assert run("--lookback-days", "1") == 0
    assert run.entries() == {R1: NEW_CURSOR}


def _entry(value, key=R1):
    return json.dumps({"repos": {key: value}})


@pytest.mark.parametrize("content", [
    "", "garbage", "{}", "[]", "\udcff",
    json.dumps({"cursor": CURSOR_S}),                      # the single-cursor shape
    '{"repos": []}', _entry(5), _entry("yesterday"), _entry(CURSOR_S, "nonsense"),
    _entry("soon", "un/listed"),
    json.dumps({"repos": {R1: CURSOR_S, "ACME/one": CURSOR_S}}),
    '{"repos": {"acme/one": "%s", "acme/one": "%s"}}' % (CURSOR_S, OLD),
    json.dumps({"repos": {R1: CURSOR_S}, "cursor": CURSOR_S}),
])
@pytest.mark.parametrize("extra", [(), ("--lookback-days", "2")])
def test_unparseable_cursor_refused_never_reset(run, content, extra):
    data = content.encode("utf-8", "surrogateescape")
    run.cursor.write_bytes(data)
    run.refused(run(*extra))
    assert run.cursor.read_bytes() == data


def test_cursor_that_is_a_directory_refused(run):
    run.cursor.unlink()
    run.cursor.mkdir()
    run.refused(run("--lookback-days", "2"))


# ───────────────────────────── C4 every source ─────────────────────────────

def full(run):
    gh = run.gh
    gh.add(R1, "issues", [issue(title="an old one", created=OLD, updated=IN),
                          issue(title="new issue"), issue(pr=True, title="new pr"),
                          issue("alice", pr=True)])
    gh.add(R1, "issues/comments", [comment(body="conv"), comment(created=OLD, updated=IN,
                                                                 body="changed"),
                                   comment(created=OLD, updated=OLD, body="stale")])
    gh.add(R1, "pulls/comments", [comment(body="line note")])
    gh.pulls[R1] = [[pull(7), pull(6, updated=IN), pull(5, updated=OLD)]]
    gh.add(R1, "pulls/7/reviews", [review(body="looks odd"), review(submitted=None, state="PENDING"),
                                   review(submitted=OLD, body="ancient")])
    gh.add(R1, "pulls/6/reviews", [review(state="APPROVED", body="")])
    gh.add(R1, "comments", [comment(body="on a commit"), comment(created=OLD, body="old commit")])
    gh.discussions[R1] = {None: conn([discussion(created=OLD, comments=conn([
        dcomment(body="fresh dc", replies=conn([reply(body="fresh reply"),
                                                reply(created=OLD, edited=IN, body="edited reply"),
                                                reply(created=OLD, body="old reply")])),
        dcomment(created=OLD, edited=IN, body="edited dc"),
    ])), discussion(title="brand new talk")])}


def test_every_source_counted_and_listed(run):
    full(run)
    assert run() == 0
    expect = {"issues": (2, 1), "pull requests": (2, 1), "issue comments": (3, 2),
              "review comments": (1, 1), "reviews": (4, 2), "commit comments": (2, 1),
              "discussions": (2, 1), "discussion comments": (2, 2), "discussion replies": (3, 2)}
    for source, (read, outside) in expect.items():
        assert f"read {read}, outside {outside}" in run.count(source), source
    listed = run.section("OUTSIDE ITEMS")
    for text in ("new issue", "new pr", "conv", "changed", "line note", "looks odd",
                 "on a commit", "brand new talk", "fresh dc", "edited dc", "fresh reply",
                 "edited reply"):
        assert text in listed, text
    for text in ("an old one", "stale", "ancient", "old commit", "old reply"):
        assert text not in listed, text
    assert run.out == run.text()
    # a PR not updated in the window is not asked for its reviews
    assert f"repos/{R1}/pulls/5/reviews" not in run.gh.paths()


UPDATED = "(created before the window, updated in it)"


def test_markers_say_only_what_is_known(run):
    full(run)
    run.gh.add(R1, "pulls/comments", [comment(created=OLD, updated=IN, body="late pending")])
    run.gh.add(R1, "comments", [comment(created=OLD, updated=IN, body="old commit note")])
    assert run() == 0
    lines = run.section("OUTSIDE ITEMS").splitlines()

    def line(text):
        return next(ln for ln in lines if ln.endswith("| " + text))

    for text, kind in (("changed", "issue comment"), ("late pending", "review comment"),
                       ("old commit note", "commit comment")):
        assert line(text).startswith(f"  - {kind} {UPDATED} | "), line(text)
    for text, kind in (("edited dc", "discussion comment"), ("edited reply", "discussion reply")):
        assert line(text).startswith(f"  - {kind} (edited) | "), line(text)
    for text in ("conv", "fresh dc"):
        assert "(" not in line(text).split("|")[0], line(text)


def test_item_line_carries_kind_author_time_url_text(run):
    item = comment("stranger", body="hello there")
    run.gh.add(R1, "issues/comments", [item])
    assert run() == 0
    line = next(ln for ln in run.section("OUTSIDE ITEMS").splitlines() if "hello there" in ln)
    assert line.strip() == f"- issue comment | stranger | {IN} | {item['html_url']} | hello there"


def test_created_exactly_at_start_is_listed(run):
    run.gh.add(R1, "comments", [comment(created=CURSOR_S)])
    assert run() == 0
    assert "read 1, outside 1" in run.count("commit comments")


# ───────────────────────────── C5 pages and shapes ─────────────────────────────

def test_rest_multi_page(run):
    for tail in ("issues", "issues/comments", "pulls/comments", "comments"):
        make = issue if tail == "issues" else comment
        run.gh.add(R1, tail, [make() for _ in range(100)], [make()])
    run.gh.pulls[R1] = [[pull(n) for n in range(1, 101)], [pull(101), pull(102, updated=OLD)],
                        [pull(103, updated=OLD)]]
    run.gh.add(R1, "pulls/101/reviews", [review()], [review(body="second page review")])
    assert run() == 0
    for source in ("issues", "issue comments", "review comments", "commit comments"):
        assert "read 101, outside 101" in run.count(source), source
    assert "read 2, outside 2" in run.count("reviews")
    assert "second page review" in run.text()
    pages = [c for c in run.gh.calls if c[3:4] == [f"repos/{R1}/pulls"]]
    assert not any("page=3" in c for c in pages), "the walk stops at the end of the window"


def reads(run, path):
    return run.gh.paths().count(path)


def two_pages(path, first, second):
    return [numbered(path, [first, second], 1), numbered(path, [first, second], 2)]


def test_list_of_two_pages_is_read_twice_and_both_reads_count(run):
    path = f"repos/{R1}/comments"
    a, b, late = comment(), comment(), comment(body="skipped by the first read")
    run.gh.sequence[path] = two_pages(path, [a], [b]) + two_pages(path, [b], [late])
    assert run() == 0
    assert reads(run, path) == 4
    assert "read 3, outside 3" in run.count("commit comments")
    assert "skipped by the first read" in run.text()


@pytest.mark.parametrize("size", [99, 100])
def test_list_of_one_page_is_read_once(run, size):
    run.gh.add(R1, "comments", [comment() for _ in range(size)])
    assert run() == 0
    assert reads(run, f"repos/{R1}/comments") == 1


@pytest.mark.parametrize("tail,sources", [
    ("issues", ("issues", "pull requests")), ("issues/comments", ("issue comments",)),
    ("pulls/comments", ("review comments",)), ("comments", ("commit comments",))])
def test_failed_second_read_fails_the_source(run, tail, sources):
    path = f"repos/{R1}/{tail}"
    make = issue if tail == "issues" else comment
    run.gh.sequence[path] = two_pages(path, [make()], [make()]) + [
        repo_watch.IntegrityError(f"{path}: HTTP 404")]
    assert_failed(run, run(), sources)


def test_second_read_of_reviews_and_members(run):
    run.gh.pulls[R1] = [[pull(3)]]
    path = f"repos/{R1}/pulls/3/reviews"
    first = [review(), review(state="PENDING", submitted=None)]
    run.gh.sequence[path] = (two_pages(path, first[:1], first[1:])
                             + two_pages(path, first, [review(body="late review")]))
    members = f"orgs/{ORG}/members"
    me, other = [{"login": "watcher"}], [{"login": "m1"}]
    run.gh.sequence[members] = (two_pages(members, me, other)
                                + two_pages(members, me, [{"login": "Joined"}]))
    run.gh.add(R1, "comments", [comment("joined", body="from a member seen second")])
    assert run() == 0
    assert "read 3, outside 2" in run.count("reviews")
    assert "late review" in run.text() and "from a member seen second" not in run.text()


# ───────────────────────────── C5 the Link header ─────────────────────────────

def test_next_url_is_followed_as_given(run):
    path = f"repos/{R1}/comments"
    run.gh.add(R1, "comments", [comment()], [comment(body="on page two")])
    assert run() == 0
    assert "on page two" in run.text()
    assert ["api", "-X", "GET", f"{API}{path}?page=2", "-i"] in run.gh.calls


@pytest.mark.parametrize("link", [
    f'<{API}x?page=1>; rel="prev"', f'<{API}x?page=9>; rel="last", <{API}x?page=1>; rel="first"'])
def test_link_without_next_is_the_last_page(run, link):
    path = f"repos/{R1}/comments"
    run.gh.raw[path] = http([comment()], link=link)
    assert run() == 0
    assert reads(run, path) == 1


def test_link_header_name_and_order_of_entries(run):
    path = f"repos/{R1}/comments"
    last = numbered(path, [[], [comment(body="second")]], 2)
    first = ("HTTP/2.0 200 OK\r\nlink: <" + API + "x?page=1>; rel=\"prev\", <" + API + path
             + "?page=2>; rel=\"next\"\r\n\r\n" + json.dumps([comment(body="first")]))
    run.gh.sequence[path] = [first, last, first, last]
    assert run() == 0
    assert "read 2, outside 2" in run.count("commit comments")


@pytest.mark.parametrize("url", [
    "https://example.com/repos/x?page=2", "http://api.github.com/repos/x?page=2",
    "https://api.github.com.example.com/x", "https://api.github.com@example.com/x",
    "/repos/x?page=2",
])
def test_next_link_off_the_api_host_is_an_error_and_not_followed(run, url):
    path = f"repos/{R1}/comments"
    run.gh.raw[path] = http([], link=next_link(url))
    assert_failed(run, run(), ("commit comments",))
    assert reads(run, path) == 1
    assert not any(url in argv for argv in run.gh.calls)


def test_next_link_that_repeats_is_an_error(run):
    path = f"repos/{R1}/comments"
    run.gh.raw[path] = http([comment()], link=next_link(f"{API}{path}?page=2"))
    assert_failed(run, run(), ("commit comments",))
    assert reads(run, path) == 2


@pytest.mark.parametrize("link", [
    "garbage", "", f'{API}x?page=2; rel="next"',
    f'<{API}x?page=2>; rel="next", <{API}x?page=3>; rel="next"'])
def test_unreadable_link_header_is_an_error(run, link):
    run.gh.raw[f"repos/{R1}/comments"] = http([], link=link)
    assert_failed(run, run(), ("commit comments",))


@pytest.mark.parametrize("raw", ["[]", "HTTP/2.0 200 OK\nDate: x"])
def test_page_without_headers_is_an_error(run, raw):
    run.gh.raw[f"repos/{R1}/comments"] = raw
    assert_failed(run, run(), ("commit comments",))


# ───────────────────────────── C13 server errors ─────────────────────────────

@pytest.mark.parametrize("status", [500, 502, 503, 504])
def test_server_error_is_retried(run, status):
    path = f"repos/{R1}/comments"
    run.gh.sequence[path] = [transient(status), transient(status),
                             http([comment(body="third time")])]
    assert run() == 0
    assert "third time" in run.text()
    assert WAITS == [2, 5] and reads(run, path) == 3


def test_only_the_failed_page_is_asked_again(run):
    path = f"repos/{R1}/issues/comments"
    pages = [[comment()], [comment()]]
    one, two = numbered(path, pages, 1), numbered(path, pages, 2)
    run.gh.sequence[path] = [one, transient(), two, one, two]
    assert run() == 0
    asked = [c[3] for c in run.gh.calls if c[1] != "graphql" and path in c[3]]
    assert asked == [path, f"{API}{path}?page=2", f"{API}{path}?page=2", path,
                     f"{API}{path}?page=2"]
    assert WAITS == [2]


def test_fourth_failure_is_an_error_naming_the_attempts(run):
    path = f"repos/{R1}/comments"
    run.gh.sequence[path] = [transient() for _ in range(5)]
    assert_failed(run, run(), ("commit comments",))
    assert "4 attempts" in run.line(f"ERROR {R1} commit comments: ")
    assert WAITS == [2, 5, 15] and reads(run, path) == 4


def test_fourth_attempt_may_succeed(run):
    run.gh.sequence[f"repos/{R1}/comments"] = [transient(), transient(), transient(), http([])]
    assert run() == 0
    assert WAITS == [2, 5, 15]


def test_other_failures_are_not_retried(run):
    path = f"repos/{R1}/comments"
    run.gh.sequence[path] = [repo_watch.IntegrityError(f"{path}: gh exited 1: (HTTP 404)")]
    assert_failed(run, run(), ("commit comments",))
    assert WAITS == [] and reads(run, path) == 1
    assert "attempts" not in run.line(f"ERROR {R1} commit comments: ")


def test_pulls_walk_reviews_user_and_members_are_retried(run):
    run.gh.pulls[R1] = [[pull(3)]]
    run.gh.add(R1, "pulls/3/reviews", [review(body="after retries")])
    run.gh.sequence[f"repos/{R1}/pulls"] = [transient()]
    run.gh.sequence[f"repos/{R1}/pulls/3/reviews"] = [transient()]
    run.gh.sequence["user"] = [transient()]
    run.gh.sequence[f"orgs/{ORG}/members"] = [transient()]
    assert run() == 0
    assert "after retries" in run.text()
    assert WAITS == [2, 2, 2, 2]


@pytest.mark.parametrize("op", ["Discussions", "DiscussionComments", "Replies"])
def test_graphql_query_is_retried(run, op):
    run.gh.discussions[R1] = {None: conn([discussion(comments=conn(
        [dcomment(ident="C1", replies=conn([], "r2"))], "c2"), ident="D1")])}
    run.gh.dcomments[("D1", "c2")] = conn([])
    run.gh.replies[("C1", "r2")] = conn([])
    run.gh.gql_sequence[op] = [transient(), transient(503)]
    assert run() == 0
    assert WAITS == [2, 5]


def test_graphql_gives_up_after_four_attempts(run):
    run.gh.gql_sequence["Discussions"] = [transient() for _ in range(4)]
    assert_failed(run, run(), GQL_SOURCES)
    assert "4 attempts" in run.line(f"ERROR {R1} discussions: ")


def test_graphql_errors_in_the_body_are_not_retried(run):
    run.gh.gql_override["Discussions"] = '{"errors": [{"message": "HTTP 502"}]}'
    assert_failed(run, run(), GQL_SOURCES)
    assert WAITS == []


@pytest.mark.parametrize("stderr,server", [
    ("gh: Server Error (HTTP 502)\n", True), ("gh: Bad Gateway (HTTP 500)\n", True),
    ("gh: HTTP 503\n", True), ("gh: HTTP 504: Gateway Timeout (https://api.github.com/graphql)\n", True),
    ("x" * 300 + "\ngh: Server Error (HTTP 502)\n", True),
    ("gh: Not Found (HTTP 404)\n", False), ("gh: HTTP 429\n", False),
    ("gh: Not Implemented (HTTP 501)\n", False), ("gh: Validation Failed (HTTP 422)\n", False),
    ("dial tcp: i/o timeout\n", False),
])
def test_seam_tells_server_errors_apart(monkeypatch, stderr, server):
    monkeypatch.setattr(repo_watch.subprocess, "run",
                        lambda argv, **kw: subprocess.CompletedProcess(argv, 1, "", stderr))
    with pytest.raises(repo_watch.IntegrityError) as exc:
        repo_watch._gh(["api", "-X", "GET", "user"])
    assert isinstance(exc.value, repo_watch.ServerError) is server


def test_default_sleep_is_the_real_one():
    src = _TOOL.read_text(encoding="utf-8")
    assert "\n_sleep = time.sleep\n" in src


def test_item_skipped_on_a_later_pulls_page_is_found(run):
    gh = run.gh
    gh.pulls[R1] = [[pull(1)], [pull(2)], [pull(4)]]
    gh.add(R1, "pulls/3/reviews", [review(body="shifted back a page")])
    done = []

    class Deleting:
        calls = gh.calls

        def __call__(self, argv):
            out = gh(argv)
            if argv[1] != "graphql" and argv[3] == f"repos/{R1}/pulls" and "page=3" in argv \
                    and not done:
                done.append(1)
                gh.pulls[R1] = [[pull(1)], [pull(2), pull(3)], [pull(4)]]
            return out

    run.gh = Deleting()
    assert run() == 0
    assert "shifted back a page" in run.text()


def test_pulls_walk_continues_after_a_short_page(run):
    run.gh.pulls[R1] = [[pull(1)], [pull(2)]]
    run.gh.add(R1, "pulls/2/reviews", [review(body="on the second page")])
    assert run() == 0
    assert "on the second page" in run.text()


def test_pull_moved_to_the_front_during_the_walk_is_still_read(run):
    gh = run.gh
    gh.pulls[R1] = [[pull(1)], [pull(2, updated=OLD)]]
    gh.add(R1, "pulls/9/reviews", [review(body="moved while walking")])
    seen = []

    def moving(argv):
        out = gh(argv)
        if argv[1] != "graphql" and argv[3] == f"repos/{R1}/pulls" and "page=2" in argv and not seen:
            seen.append(1)
            gh.pulls[R1] = [[pull(9), pull(1)], [pull(2, updated=OLD)]]
        return out

    run.monkeypatch.setattr(repo_watch, "_gh", moving)
    rc = repo_watch.main(["outside", "--repos", str(run.repos), "--org", ORG, "--cursor", str(run.cursor),
                             "--report", str(run.report), "--now", NOW_S])
    assert rc == 0
    assert "moved while walking" in run.text()


def test_repeated_item_across_pages_counted_once(run):
    item = comment()
    run.gh.add(R1, "comments", [item], [item])
    assert run() == 0
    assert "read 1, outside 1" in run.count("commit comments")


def test_graphql_three_levels_paged(run):
    gh = run.gh
    d1 = discussion(title="first talk", ident="D1", comments=conn(
        [dcomment(body="c-page-1", ident="C1",
                  replies=conn([reply(body="r-page-1")], "r2"))], "c2"))
    d2 = discussion(title="second talk", created=OLD, ident="D2")
    gh.discussions[R1] = {None: conn([d1], "p2"), "p2": conn([d2])}
    gh.dcomments[("D1", "c2")] = conn(
        [dcomment(body="c-page-2", ident="C2", replies=conn([reply(body="r-c2-p1")], "x2"))], "c3")
    gh.dcomments[("D1", "c3")] = conn([dcomment(body="c-page-3")])
    gh.replies[("C1", "r2")] = conn([reply(body="r-page-2")], "r3")
    gh.replies[("C1", "r3")] = conn([reply(body="r-page-3")])
    gh.replies[("C2", "x2")] = conn([reply(body="r-c2-p2")])
    assert run() == 0
    assert "read 2, outside 1" in run.count("discussions")
    assert "read 3, outside 3" in run.count("discussion comments")
    assert "read 5, outside 5" in run.count("discussion replies")
    for text in ("c-page-3", "r-page-3", "r-c2-p2"):
        assert text in run.text()


def test_old_discussions_are_not_where_paging_stops(run):
    run.gh.discussions[R1] = {
        None: conn([discussion(created=OLD)], "p2"),
        "p2": conn([discussion(created=OLD, comments=conn(
            [dcomment(created=OLD, replies=conn([reply(body="new on old")]))]))])}
    assert run() == 0
    assert "new on old" in run.text()


def assert_failed(run, rc, sources, repo=R1):
    assert rc == 3, (rc, run.err)
    for source in sources:
        assert run.line(f"ERROR {repo} {source}: ")
        assert not any(ln.startswith(f"{repo} {source}: ") for ln in run.text().splitlines())
    assert run.cursor_value() == CURSOR_S
    assert run.out == run.text()


TAILS = [("issues", ("issues", "pull requests")), ("issues/comments", ("issue comments",)),
         ("pulls/comments", ("review comments",)), ("pulls", ("reviews",)),
         ("comments", ("commit comments",))]


@pytest.mark.parametrize("tail,sources", TAILS)
@pytest.mark.parametrize("raw", ["", '{"message": "Not Found"}', "not json", "[1]", "[null]",
                                 '[{"no": "fields"}]', '[] {"message": "late"}'])
def test_wrong_shape_is_an_error_not_zero(run, tail, sources, raw):
    run.gh.raw[f"repos/{R1}/{tail}"] = raw if tail == "pulls" else raw_page(raw)
    assert_failed(run, run(), sources)
    assert reads(run, f"repos/{R1}/{tail}") == 1 and WAITS == []


@pytest.mark.parametrize("bad", [
    {"user": None, "created_at": "soon", "updated_at": IN, "html_url": "u", "body": ""},
    {"created_at": IN, "updated_at": IN, "html_url": "u", "body": ""},
    {"user": {}, "created_at": IN, "updated_at": IN, "html_url": "u", "body": ""},
    {"user": None, "created_at": IN, "html_url": "u", "body": ""},
])
def test_item_with_missing_or_bad_field_is_an_error(run, bad):
    run.gh.add(R1, "comments", [bad])
    assert_failed(run, run(), ("commit comments",))


def test_submitted_review_without_time_is_an_error(run):
    run.gh.pulls[R1] = [[pull(3)]]
    run.gh.add(R1, "pulls/3/reviews", [review(submitted=None, state="COMMENTED")])
    assert_failed(run, run(), ("reviews",))


def _gql(page):
    return json.dumps({"data": {"repository": {"hasDiscussionsEnabled": True,
                                               "discussions": page}}})


@pytest.mark.parametrize("raw", [
    "", "[]", "not json", '{"data": null}', '{"data": {"repository": null}}',
    '{"errors": [{"message": "rate limited"}]}',
    json.dumps({"errors": [{"message": "partial"}], "data": {"repository": {
        "hasDiscussionsEnabled": True, "discussions": conn([])}}}),
    json.dumps({"data": {"repository": {"discussions": conn([])}}}),
    _gql({"nodes": []}),
    _gql({"pageInfo": {"endCursor": "x"}, "nodes": []}),
    _gql({"pageInfo": {"hasNextPage": True, "endCursor": None}, "nodes": []}),
    _gql({"pageInfo": {"hasNextPage": False}}),
    _gql(conn([None])),
])
def test_graphql_wrong_shape_is_an_error(run, raw):
    run.gh.gql_override["Discussions"] = raw
    assert_failed(run, run(), GQL_SOURCES)


def test_graphql_cursor_that_does_not_advance_is_an_error(run):
    run.gh.discussions[R1] = {None: conn([], "p"), "p": conn([], "p")}
    assert_failed(run, run(), GQL_SOURCES)


@pytest.mark.parametrize("op", ["DiscussionComments", "Replies"])
@pytest.mark.parametrize("value", ['{"data": {"node": null}}', '{"data": {"node": {}}}', "boom"])
def test_graphql_follow_up_failure_is_an_error(run, op, value):
    run.gh.discussions[R1] = {None: conn([discussion(comments=conn(
        [dcomment(ident="C1", replies=conn([], "r2"))], "c2"), ident="D1")])}
    run.gh.dcomments[("D1", "c2")] = conn([])
    run.gh.replies[("C1", "r2")] = conn([])
    if value == "boom":
        value = repo_watch.IntegrityError("api graphql: gh exited 1")
    run.gh.gql_override[op] = value
    assert_failed(run, run(), GQL_SOURCES)


# ───────────────────────────── C6 failures and discussions off ─────────────────────────────

def test_one_failed_source_leaves_the_others_reported(run):
    run.repos.write_text(f"{R1}\n{R2}\n", encoding="utf-8")
    run.gh.add(R1, "issues/comments", [comment(body="still seen")])
    run.gh.add(R2, "comments", [comment(body="other repo")])
    run.gh.fail[f"repos/{R1}/comments"] = "gh exited 1: HTTP 502"
    rc = run()
    assert_failed(run, rc, ("commit comments",))
    assert "HTTP 502" in run.line(f"ERROR {R1} commit comments: ")
    assert "read 1, outside 1" in run.count("issue comments")
    assert "read 1, outside 1" in run.count("commit comments", R2)
    assert "still seen" in run.text() and "other repo" in run.text()


def test_unreadable_repository(run):
    for tail, _ in TAILS:
        run.gh.fail[f"repos/{R1}/{tail}"] = "gh exited 1: HTTP 404"
    run.gh.gql_override["Discussions"] = repo_watch.IntegrityError("api graphql: HTTP 404")
    rc = run()
    assert_failed(run, rc, SOURCES)
    assert "read 0" not in run.text()


def test_failed_review_page_fails_the_reviews_source(run):
    run.gh.pulls[R1] = [[pull(3), pull(4)]]
    run.gh.add(R1, "pulls/3/reviews", [review()])
    run.gh.fail[f"repos/{R1}/pulls/4/reviews"] = "gh exited 1"
    assert_failed(run, run(), ("reviews",))


def test_error_message_is_one_clean_line(run):
    run.gh.fail[f"repos/{R1}/comments"] = "bad\x1b[31m\nERROR forged‮"
    run()
    line = run.line(f"ERROR {R1} commit comments: ")
    assert "\x1b" not in line and "‮" not in line and "ERROR forged" in line


def test_discussions_off_is_not_an_error(run):
    run.gh.disabled.add(R1)
    assert run() == 0
    assert run.line(f"{R1} discussions: ") == f"{R1} discussions: off"
    assert run.cursor_value() == NEW_CURSOR
    assert not any(ln.startswith(f"{R1} discussion comments") for ln in run.text().splitlines())


# ───────────────────────────── C7 authors ─────────────────────────────

def test_ghost_is_outside(run):
    run.gh.add(R1, "comments", [comment(None)])
    run.gh.discussions[R1] = {None: conn([discussion(None)])}
    assert run() == 0
    assert "read 1, outside 1" in run.count("commit comments")
    assert "read 1, outside 1" in run.count("discussions")
    assert run.section("OUTSIDE ITEMS").count("| ghost |") == 2


def test_bots_listed_apart(run):
    run.gh.add(R1, "comments", [comment("dep[bot]", type_="Bot", body="bump"),
                                comment("person", body="human words")])
    run.gh.discussions[R1] = {None: conn([discussion("teamer", comments=conn(
        [dcomment("helper", typename="Bot", body="automated")]))])}
    assert run() == 0
    assert "read 2, outside 1, bots 1" in run.count("commit comments")
    assert "read 1, outside 0, bots 1" in run.count("discussion comments")
    bots, outside = run.section("BOTS"), run.section("OUTSIDE ITEMS")
    assert "bump" in bots and "automated" in bots and "| helper[bot] |" in bots
    assert "bump" not in outside and "automated" not in outside and "human words" in outside


def test_also_team_bot_matches_both_api_spellings(run):
    extra = run.tmp / "team.txt"
    extra.write_text("Helper[bot]\n", encoding="utf-8")
    run.gh.add(R1, "comments", [comment("helper[bot]", type_="Bot", body="rest side")])
    run.gh.discussions[R1] = {None: conn([discussion("alice", comments=conn(
        [dcomment("helper", typename="Bot", body="graph side"),
         dcomment("helper", body="a person with the bare name")]))])}
    assert run("--also-team", str(extra)) == 0
    assert "rest side" not in run.text() and "graph side" not in run.text()
    assert "a person with the bare name" in run.section("OUTSIDE ITEMS")


def test_items_grouped_by_repository(run):
    run.repos.write_text(f"{R1}\n{R2}\n", encoding="utf-8")
    run.gh.add(R1, "comments", [comment(body="in one")])
    run.gh.add(R2, "comments", [comment(body="in two")])
    assert run() == 0
    body = run.section("OUTSIDE ITEMS")
    assert body.index(R1) < body.index("in one") < body.index(R2 + " (") < body.index("in two")


# ───────────────────────────── C8 outsider text ─────────────────────────────

def test_outsider_text_is_one_clean_line(run):
    nasty = "a\x1b[2J\r\nb\tc d e‮f⁦g​h\x00i\x85j\x7fk\ud800l"
    run.gh.add(R1, "issues", [issue(title=nasty)])
    run.gh.add(R1, "comments", [comment(body="x\n== BOTS ==\nERROR forged")])
    assert run() == 0
    for ch in run.text():
        assert ch == "\n" or unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp"), repr(ch)
    assert any(ln.endswith("| a[2J b c d efghi j" "kl") for ln in run.text().splitlines())
    assert run.text().splitlines().count("== BOTS ==") == 1
    assert not any(ln.startswith("ERROR") for ln in run.text().splitlines())


def test_text_truncated_to_160(run):
    run.gh.add(R1, "comments", [comment(body="z" * 500)])
    assert run() == 0
    line = next(ln for ln in run.text().splitlines() if "zzz" in ln)
    assert len(line.rsplit("| ", 1)[1]) == 160


def test_review_without_body_and_null_body(run):
    run.gh.pulls[R1] = [[pull(3)]]
    run.gh.add(R1, "pulls/3/reviews", [review(state="APPROVED", body=None)])
    assert run() == 0
    assert "- review APPROVED | stranger |" in run.text()


# ───────────────────────────── C9 the cursor ─────────────────────────────

def test_cursor_advances_to_start_minus_600(run):
    assert run() == 0
    assert run.cursor_value() == NEW_CURSOR
    assert sorted(p.name for p in run.tmp.iterdir()) == ["cursor.json", "report.txt", "repos.txt"]


HELD = "cursor not moved:"


def test_window_starting_after_the_entry_keeps_it_and_says_so(run):
    assert run("--lookback-days", "2") == 0
    assert run.cursor_value() == CURSOR_S
    note = run.line(HELD)
    assert R1 in note and "2026-11-12T12:00:00Z" in note and CURSOR_S in note
    assert note in run.out.splitlines()
    assert run.out == run.text()


def test_the_held_rule_applies_to_each_repository(run):
    two_repos(run)
    run.cursor.write_text(cursors(**{R2: "2026-11-13T00:00:00Z"}), encoding="utf-8")
    assert run("--lookback-days", "2") == 0
    assert run.entries() == {R1: CURSOR_S, R2: NEW_CURSOR}
    note = run.line(HELD)
    assert R1 in note and R2 not in note


@pytest.mark.parametrize("cursor", ["2026-11-10T12:00:00Z",   # equal to the window start
                                    "2026-11-11T00:00:00Z"])  # window starts before it
def test_window_starting_at_or_before_the_cursor_advances(run, cursor):
    run.cursor.write_text(cursors(**{R1: cursor}), encoding="utf-8")
    assert run("--lookback-days", "4") == 0
    assert run.cursor_value() == NEW_CURSOR
    assert HELD not in run.text()


def test_no_previous_cursor_advances_without_a_note(run):
    run.cursor.unlink()
    assert run("--lookback-days", "2") == 0
    assert run.cursor_value() == NEW_CURSOR
    assert HELD not in run.text()


def test_a_failed_source_moves_no_entry(run):
    two_repos(run)
    before = run.cursor.read_text(encoding="utf-8")
    run.gh.fail[f"repos/{R2}/comments"] = "gh exited 1"
    assert run() == 3
    assert run.cursor.read_text(encoding="utf-8") == before


@pytest.mark.parametrize("existing", [None, 0o644], ids=["new file", "existing 0644 file"])
def test_a_written_cursor_has_mode_0600(run, existing):
    """The cursor is private by design: 0600 whether or not a wider file was there."""
    if existing is None:
        run.cursor.unlink()
        extra = ("--lookback-days", "4")  # no entry to start from
    else:
        os.chmod(run.cursor, existing)
        extra = ()  # a window starting after the entry would leave the cursor unwritten
    old_umask = os.umask(0o022)
    try:
        assert run(*extra) == 0
    finally:
        os.umask(old_umask)
    assert run.cursor.stat().st_mode & 0o777 == 0o600, oct(run.cursor.stat().st_mode)
    assert run.entries() == {R1: NEW_CURSOR, **({} if existing is None else {R2: CURSOR_S})}
    assert sorted(p.name for p in run.tmp.iterdir()) == ["cursor.json", "report.txt", "repos.txt"]


# ───────────────────────────── C11 GitHub's time ─────────────────────────────

@pytest.mark.parametrize("raw", [
    http({"login": "watcher"}, None), http({"login": "watcher"}, "soon"),
    http({"login": "watcher"}, ""), http({"login": "watcher"}, "Sat, 14 Nov 2026 12:00:00"),
    json.dumps({"login": "watcher"}),
    'Date: Sat, 14 Nov 2026 12:00:00 GMT\n\n{"login": "watcher"}',
])
def test_missing_or_unreadable_date_header_refused(run, raw):
    run.gh.raw["user"] = raw
    before = run.cursor.read_bytes()
    run.refused(run())
    assert run.cursor.read_bytes() == before


def test_date_header_name_and_line_ends(run):
    run.gh.raw["user"] = ("HTTP/2.0 200 OK\r\ndate: Sat, 14 Nov 2026 11:00:00 GMT\r\n\r\n"
                          '{"login": "watcher"}')
    assert run() == 0
    assert run.cursor_value() == "2026-11-14T10:50:00Z"


@pytest.mark.parametrize("github,value", [
    ("2026-11-14T11:00:00Z", "2026-11-14T10:50:00Z"),
    ("2026-11-14T13:00:00Z", NEW_CURSOR),
])
def test_entry_takes_the_earlier_clock(run, github, value):
    run.gh.date = http_date(github)
    assert run() == 0
    assert run.cursor_value() == value
    assert "clocks differ" not in run.text()  # --now was given


def test_lookback_counts_from_the_earlier_clock(run):
    run.gh.date = http_date("2026-11-14T11:00:00Z")
    assert run("--lookback-days", "30") == 0
    assert run.line(f"{R1} window start: ").endswith("2026-10-15T11:00:00Z")


def without_now(run):
    run.monkeypatch.setattr(repo_watch, "_gh", run.gh)
    rc = repo_watch.main(["outside", "--repos", str(run.repos), "--org", ORG, "--cursor",
                          str(run.cursor), "--report", str(run.report), "--lookback-days", "1"])
    run.capsys.readouterr()
    return rc


@pytest.mark.parametrize("skew,noted", [(-3600, True), (3600, True), (-300, False), (0, False)])
def test_clock_difference_is_reported(run, skew, noted):
    run.cursor.unlink()
    github = datetime.now(timezone.utc).replace(microsecond=0) + timedelta(seconds=skew)
    run.gh.date = http_date(github.strftime("%Y-%m-%dT%H:%M:%SZ"))
    assert without_now(run) == 0
    assert ("clocks differ" in run.text()) is noted
    value = datetime.strptime(run.cursor_value(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert value <= github - timedelta(seconds=600)


@pytest.mark.parametrize("extra", [(), ("--lookback-days", "2")])
def test_entry_later_than_both_clocks_is_refused_with_exit_2(run, extra):
    run.cursor.write_text(cursors(**{R1: "2027-01-01T00:00:00Z"}), encoding="utf-8")
    before = run.cursor.read_bytes()
    with pytest.raises(SystemExit) as exc:
        run(*extra)
    assert exc.value.code == 2
    assert not run.report.exists() and run.cursor.read_bytes() == before


@pytest.mark.parametrize("github,entry", [
    ("2026-11-14T11:00:00Z", "2026-11-14T11:30:00Z"),   # later than GitHub, not than now
    ("2026-11-14T13:00:00Z", "2026-11-14T12:30:00Z"),   # later than now, not than GitHub
])
def test_entry_later_than_only_one_clock_is_accepted(run, github, entry):
    run.gh.date = http_date(github)
    run.cursor.write_text(cursors(**{R1: entry}), encoding="utf-8")
    assert run() == 0


def test_future_entry_of_an_unlisted_repository_is_kept(run):
    run.cursor.write_text(cursors(**{"else/where": "2027-01-01T00:00:00Z"}), encoding="utf-8")
    assert run() == 0
    assert run.entries()["else/where"] == "2027-01-01T00:00:00Z"
    assert run.cursor_value() == NEW_CURSOR


# ───────────────────────────── C12 four distinct files ─────────────────────────────

@pytest.mark.parametrize("first,second", [
    ("report", "cursor"), ("report", "repos"), ("cursor", "repos"),
    ("report", "also"), ("cursor", "also"), ("repos", "also"),
])
@pytest.mark.parametrize("spelling", ["same", "dotted", "symlink"])
def test_the_four_files_must_be_distinct(run, first, second, spelling):
    also = run.tmp / "team.txt"
    also.write_text("friend\n", encoding="utf-8")
    paths = {"report": run.report, "cursor": run.cursor, "repos": run.repos, "also": also}
    run.report.write_text("an earlier report\n", encoding="utf-8")
    target = paths[second]
    if spelling == "same":
        alias = str(target)
    elif spelling == "dotted":
        alias = f"{run.tmp}/./{target.name}"
    else:
        link = run.tmp / "link"
        link.symlink_to(target)
        alias = str(link)
    paths[first] = alias
    watched = (run.cursor, run.repos, run.report, also)
    before = {p.name: p.read_bytes() for p in watched}
    run.monkeypatch.setattr(repo_watch, "_gh", run.gh)
    with pytest.raises(SystemExit) as exc:
        repo_watch.main(["outside", "--org", ORG, "--now", NOW_S, "--lookback-days", "2",
                         "--repos", str(paths["repos"]), "--cursor", str(paths["cursor"]),
                         "--report", str(paths["report"]), "--also-team", str(paths["also"])])
    assert exc.value.code == 2
    assert "distinct" in run.capsys.readouterr().err
    assert run.gh.calls == []
    assert {p.name: p.read_bytes() for p in watched} == before


def test_outside_help_states_what_is_not_detected(run):
    with pytest.raises(SystemExit):
        repo_watch.main(["outside", "--help"])
    text = " ".join(run.capsys.readouterr().out.split())
    assert "NOT detected" in text
    missed = text.split("NOT detected", 1)[1]
    for words in ("title or body of an issue or pull request", "body of a review",
                  "title or body of a discussion", "reactions", "transferred or converted",
                  "counted but not listed", "deleted items are never seen"):
        assert words in missed, words


def test_edits_to_older_issues_reviews_and_discussions_are_not_listed(run):
    run.gh.add(R1, "issues", [issue(created=OLD, updated=IN, title="edited old issue"),
                              issue(created=OLD, updated=IN, pr=True, title="edited old pr")])
    run.gh.pulls[R1] = [[pull(3)]]
    run.gh.add(R1, "pulls/3/reviews", [review(submitted=OLD, body="edited old review")])
    old = discussion(created=OLD, title="edited old discussion")
    old["lastEditedAt"] = IN
    run.gh.discussions[R1] = {None: conn([old])}
    assert run() == 0
    assert "edited old" not in run.text()


def test_no_advance(run):
    assert run("--no-advance") == 0
    assert run.cursor_value() == CURSOR_S
    assert run.report.exists()


def test_report_write_failure_leaves_cursor(run):
    run.report = run.tmp / "no-such-dir" / "report.txt"
    run.refused(run())
    assert run.cursor_value() == CURSOR_S


def test_report_is_written_before_the_cursor_and_cursor_by_replace(run):
    order = []
    real = repo_watch.os.replace

    def spy(src, dst):
        order.append(Path(dst).name)
        assert Path(src).parent == Path(dst).parent
        real(src, dst)

    run.monkeypatch.setattr(repo_watch.os, "replace", spy)
    assert run() == 0
    assert order == ["report.txt", "cursor.json"]


def test_cursor_replace_failure_keeps_old_cursor_and_no_temp(run):
    real = repo_watch.os.replace

    def failing(src, dst):
        if Path(dst).name == "cursor.json":
            raise OSError("disk full")
        real(src, dst)

    run.monkeypatch.setattr(repo_watch.os, "replace", failing)
    assert run() == 3
    assert run.err.startswith("ERROR:")
    assert run.cursor_value() == CURSOR_S
    assert sorted(p.name for p in run.tmp.iterdir()) == ["cursor.json", "report.txt", "repos.txt"]


# ───────────────────────────── C10 read-only and the seam ─────────────────────────────

def test_only_gets_and_graphql_queries(run):
    full(run)
    run.gh.discussions[R1] = {None: conn([discussion(ident="D1", comments=conn(
        [dcomment(ident="C1", replies=conn([], "r2"))], "c2"))])}
    run.gh.dcomments[("D1", "c2")] = conn([])
    run.gh.replies[("C1", "r2")] = conn([])
    assert run() == 0
    kinds = set()
    for argv in run.gh.calls:
        if argv[1] == "graphql":
            query = next(a for a in argv if a.startswith("query="))[len("query="):]
            assert query.startswith("query ") and "mutation" not in query
            assert "-X" not in argv and "-F" not in argv
            kinds.add("graphql")
        else:
            assert argv[:3] == ["api", "-X", "GET"]
            assert argv.count("-X") == 1 and "-F" not in argv and "--method" not in argv
            kinds.add("rest")
    assert kinds == {"graphql", "rest"}


def test_graphql_helper_refuses_a_mutation(monkeypatch):
    monkeypatch.setattr(repo_watch, "_gh", lambda argv: pytest.fail("sent"))
    with pytest.raises(repo_watch.IntegrityError, match="only queries"):
        repo_watch._graphql("mutation M { x }", {})


def test_seam_runs_gh(monkeypatch):
    seen = []

    def cap(argv, **kw):
        seen.append(argv)
        return subprocess.CompletedProcess(argv, 0, "[]", "")

    monkeypatch.setattr(repo_watch.subprocess, "run", cap)
    assert repo_watch._gh(["api", "-X", "GET", "user"]) == "[]"
    assert seen == [["gh", "api", "-X", "GET", "user"]]


@pytest.mark.parametrize("effect,match", [
    (subprocess.CompletedProcess([], 1, "[]", "HTTP 500"), "HTTP 500"),
    (FileNotFoundError("gh"), "not found"),
    (OSError("exec format"), "exec format"),
    (UnicodeDecodeError("utf-8", b"\xff", 0, 1, "bad"), "UTF-8"),
])
def test_seam_failures_raise(monkeypatch, effect, match):
    def fake(argv, **kw):
        if isinstance(effect, BaseException):
            raise effect
        return effect

    monkeypatch.setattr(repo_watch.subprocess, "run", fake)
    with pytest.raises(repo_watch.IntegrityError, match=match):
        repo_watch._gh(["api", "-X", "GET", "user"])


def test_only_one_subprocess_site():
    src = _TOOL.read_text(encoding="utf-8")
    assert src.count("subprocess.") == 1
    for banned in ("urllib", "http.client", "socket", "requests"):
        assert f"import {banned}" not in src


def test_now_defaults_to_the_clock(run):
    run.cursor.unlink()  # a one-day window would start after the fixture cursor and hold it
    run.gh.date = http_date((datetime.now(timezone.utc) + timedelta(hours=1))
                            .strftime("%Y-%m-%dT%H:%M:%SZ"))
    run.monkeypatch.setattr(repo_watch, "_gh", run.gh)
    before = datetime.now(timezone.utc).replace(microsecond=0)
    rc = repo_watch.main(["outside", "--repos", str(run.repos), "--org", ORG, "--cursor", str(run.cursor),
                             "--report", str(run.report), "--lookback-days", "1"])
    after = datetime.now(timezone.utc)
    assert rc == 0
    value = datetime.strptime(run.cursor_value(), "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc)
    assert before - timedelta(seconds=600) <= value <= after - timedelta(seconds=600)


# ───────────────────────────── dispatch ─────────────────────────────

@pytest.mark.parametrize("argv", [[], ["nonsense"], ["--repos", "x"], ["Outside"]])
def test_missing_or_unknown_subcommand_is_exit_2(capsys, argv):
    assert repo_watch.main(argv) == 2
    captured = capsys.readouterr()
    assert captured.out == ""
    assert "outside" in captured.err and "triage" in captured.err


def test_main_reads_sys_argv_by_default(monkeypatch, capsys):
    monkeypatch.setattr(sys, "argv", ["repo_watch.py", "nonsense"])
    assert repo_watch.main() == 2


@pytest.mark.parametrize("flag", ["-h", "--help"])
def test_help_names_both_subcommands(capsys, flag):
    assert repo_watch.main([flag]) == 0
    out = capsys.readouterr().out
    assert "USAGE" in out
    assert "repo_watch.py outside --repos" in out
    assert "repo_watch.py triage" in out
    for code in ("0 ", "2 ", "3 "):
        assert f"\n  {code}" in out, code


@pytest.mark.parametrize("sub,needle", [("outside", "--lookback-days"), ("triage", "--since")])
def test_each_subcommand_help(capsys, sub, needle):
    with pytest.raises(SystemExit) as exc:
        repo_watch.main([sub, "--help"])
    assert exc.value.code == 0
    out = capsys.readouterr().out
    assert needle in out
    assert out.startswith(f"usage: repo_watch.py {sub} ")


def test_triage_is_a_private_sibling_without_a_command_line():
    path = Path(repo_watch.load_triage().__file__)
    assert path == _TOOL.with_name("_repo_watch_triage.py")
    assert "__main__" not in path.read_text(encoding="utf-8")


def test_triage_receives_exactly_the_remaining_arguments(monkeypatch):
    seen = []
    triage = repo_watch.load_triage()
    monkeypatch.setattr(triage, "main", lambda argv: seen.append(argv) or 7)
    assert repo_watch.main(["triage", "--json", "outside", "--help", "--"]) == 7
    assert repo_watch.main(["triage"]) == 7
    assert seen == [["--json", "outside", "--help", "--"], []]


def test_triage_usage_error_is_exit_2(capsys):
    with pytest.raises(SystemExit) as exc:
        repo_watch.main(["triage", "--no-such-flag"])
    assert exc.value.code == 2


def test_flat_installed_layout(tmp_path):
    flat = tmp_path / "plugin" / "tools"
    flat.mkdir(parents=True)
    for name in ("repo_watch.py", "_repo_watch_triage.py"):
        shutil.copy(_TOOL.with_name(name), flat / name)
    env = {k: v for k, v in os.environ.items() if k not in ("CLAUDE_PLUGIN_ROOT", "PYTHONPATH")}
    for argv, needle in ((["--help"], "triage"), (["triage", "--help"], "--since"),
                         (["outside", "--help"], "--lookback-days")):
        proc = _REAL_RUN([sys.executable, str(flat / "repo_watch.py"), *argv], cwd=tmp_path,
                         env=env, capture_output=True, text=True, timeout=60)
        assert proc.returncode == 0, proc.stderr
        assert needle in proc.stdout
    probe = ("import importlib.util as u, sys; s = u.spec_from_file_location('w', sys.argv[1]); "
             "w = u.module_from_spec(s); sys.modules['w'] = w; s.loader.exec_module(w); "
             "print(w.load_triage().__file__)")
    proc = _REAL_RUN([sys.executable, "-c", probe, str(flat / "repo_watch.py")], cwd=tmp_path,
                     env=env, capture_output=True, text=True, timeout=60)
    assert proc.stdout.strip() == str(flat / "_repo_watch_triage.py"), proc.stderr
