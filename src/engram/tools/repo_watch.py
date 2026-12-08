#!/usr/bin/env python3
"""repo_watch -- reports over repositories, and website feedback drafts, one command with subcommands.

USAGE
  repo_watch.py outside   what accounts outside the team wrote in a set of repositories
      repo_watch.py outside --repos repos.txt --org my-org --cursor cursor.json --report report.txt
  repo_watch.py triage    a report over one repository's open issues, for triage
      repo_watch.py triage --repo my-org/my-repo --since 2026-01-01
  repo_watch.py feedback-draft   one saved feedback mail into an issue draft for a hand read before posting
      repo_watch.py feedback-draft --mail mail.json --redact sender.json --out draft.json
  repo_watch.py feedback-seen    whether a feedback mail's marker is already the first line of an issue
      repo_watch.py feedback-seen --repo my-org/my-repo --marker 'feedback-mail: 0123456789abcdef'
  repo_watch.py <subcommand> --help    the flags of that subcommand

EXIT CODES
  0  a complete report was produced (findings never change it), or the draft was written
  2  usage error, including a missing or unknown subcommand
  3  integrity error (message on stderr starting ERROR:): the report was refused or is incomplete,
     or it could not be written

What each subcommand writes: outside writes only its --report file and its --cursor file; triage
and feedback-seen write nothing (stdout only); feedback-draft writes only its --out file. Against
GitHub, every subcommand only reads, and feedback-draft makes no network call at all. Standard
library and the ``gh`` command-line tool.
"""

from __future__ import annotations

import argparse
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
import time
import unicodedata
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime
from pathlib import Path

PAGE_SIZE = 100
CURSOR_OVERLAP_SECONDS = 600
CLOCK_TOLERANCE_SECONDS = 600
TEXT_LIMIT = 160
API_PREFIX = "https://api.github.com/"
RETRY_WAITS = (2, 5, 15)  # seconds before the second, third and fourth attempt
# The two forms in which ``gh api`` reports an HTTP status on standard error.
_SERVER_ERROR_RE = re.compile(r"^gh: (?:.*\(HTTP 50[0234]\)|HTTP 50[0234]\b)", re.MULTILINE)
_LINK_RE = re.compile(r"<([^<>]*)>([^<]*)")
_REL_NEXT_RE = re.compile(r';\s*rel="?next"?(?=[\s;,]|$)')
_sleep = time.sleep
MAX_LOOKBACK_DAYS = 36500
_TS_FORMAT = "%Y-%m-%dT%H:%M:%SZ"
_ORG_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*\Z")
_REPO_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*/(?!\.\.?\Z)[A-Za-z0-9._-]+\Z")
_LOGIN_RE = re.compile(r"[A-Za-z0-9][A-Za-z0-9_-]*(\[bot\])?\Z")

UPDATED_MARK = "created before the window, updated in it"

REPO_SOURCES = ("issues", "pull requests", "issue comments", "review comments", "reviews",
                "commit comments", "discussions", "discussion comments", "discussion replies")
DISCUSSION_SOURCES = REPO_SOURCES[6:]

_PAGE_INFO = "pageInfo { hasNextPage endCursor }"
_AUTHOR = "author { __typename login }"
_REPLY_FIELDS = f"url body createdAt lastEditedAt {_AUTHOR}"
_COMMENT_FIELDS = f"id {_REPLY_FIELDS} replies(first: 50) {{ {_PAGE_INFO} nodes {{ {_REPLY_FIELDS} }} }}"
# Every discussion is read, whatever its age: a new reply can sit under an old one.
_Q_DISCUSSIONS = (
    "query Discussions($owner: String!, $name: String!, $after: String) { "
    "repository(owner: $owner, name: $name) { hasDiscussionsEnabled "
    "discussions(first: 25, after: $after, orderBy: {field: CREATED_AT, direction: ASC}) { "
    f"{_PAGE_INFO} nodes {{ id url title createdAt {_AUTHOR} "
    f"comments(first: 50) {{ {_PAGE_INFO} nodes {{ {_COMMENT_FIELDS} }} }} }} }} }} }}"
)
_Q_COMMENTS = (
    "query DiscussionComments($id: ID!, $after: String) { node(id: $id) { ... on Discussion { "
    f"comments(first: 50, after: $after) {{ {_PAGE_INFO} nodes {{ {_COMMENT_FIELDS} }} }} }} }} }}"
)
_Q_REPLIES = (
    "query Replies($id: ID!, $after: String) { node(id: $id) { ... on DiscussionComment { "
    f"replies(first: 100, after: $after) {{ {_PAGE_INFO} nodes {{ {_REPLY_FIELDS} }} }} }} }} }}"
)


# ``outside --help`` prints this after the flags.
OUTSIDE_NOTES = """\
--repos holds one owner/name per line. The team is the member list of --org plus the logins in
--also-team (one per line); author_association is never consulted. In both files # starts a comment
and blank lines are ignored.

Each repository's window starts at its own entry in the --cursor file
({"repos": {"owner/name": "YYYY-MM-DDTHH:MM:SSZ"}}), or --lookback-days before now; a listed
repository with no entry needs --lookback-days. --report, --cursor, --repos and --also-team must
name distinct files.

Read per repository: issues, pull requests, issue and pull request comments, review comments,
reviews, commit comments, discussions, discussion comments and replies. Lists are read page by page,
following the Link header's next URL; a list of more than one page is read twice, so that a deletion
during the paging does not hide an item. A request that fails with HTTP 500, 502, 503 or 504 is
tried up to 4 times, waiting 2, 5 and 15 seconds; other failures are not retried. Items created in the
window are listed. A comment created earlier and updated in the window is listed too, marked
"created before the window, updated in it" (it may be an edit, or a pending review comment submitted
late); a discussion comment or reply edited in the window is marked "edited". Each source prints
"read N, outside M, bots K": N is every item the source returned, M and K are the listed items by
people outside the team and by Bot accounts. Titles and bodies written by others are data; each is
printed as one cleaned line.

The clock is GitHub's, from the Date header of the authenticated-user call, together with this
host's (or --now): the earlier of the two is used for --lookback-days and for the new entries. An
entry later than both is refused (exit 2). Without --now, a difference over 600 seconds is reported.

A source that cannot be read is printed as ERROR, never as a count; the exit code is then 3 and no
entry moves. Otherwise, after the report has been written, the entry of each repository in the run
becomes the earlier clock minus 600 seconds, so an item may be listed twice and is not lost. An
entry also stays when --lookback-days starts that repository's window later than it; the report then
says "cursor not moved" with the repository and both times, and the exit code is not changed by it.
Entries of repositories that are not in the run are kept.

NOT detected: an edit to the title or body of an issue or pull request created before the window; an
edit to the body of a review submitted before the window; an edit to the title or body of a
discussion created before the window; and reactions, which are not read at all. Items transferred or
converted into a repository with old creation dates are counted but not listed; deleted items are
never seen.
"""


class IntegrityError(Exception):
    """Something could not be read or written whole. It is never treated as an empty result."""


class ServerError(IntegrityError):
    """``gh`` reported HTTP 500, 502, 503 or 504; asking again may work."""


# ───────────────────────────── the one network seam of `outside` ─────────────────────────────

def _gh(argv: list[str]) -> str:
    """Run ``gh <argv>`` and return its standard output."""
    what = " ".join(argv[:4]) if argv[1:2] != ["graphql"] else "api graphql"
    try:
        proc = subprocess.run(["gh", *argv], capture_output=True, text=True, encoding="utf-8")
    except FileNotFoundError as exc:
        raise IntegrityError(f"{what}: the gh command-line tool was not found ({exc})") from exc
    except UnicodeDecodeError as exc:
        raise IntegrityError(f"{what}: gh output was not UTF-8 ({exc})") from exc
    except OSError as exc:
        raise IntegrityError(f"{what}: gh could not be run ({exc})") from exc
    if proc.returncode != 0:
        stderr = proc.stderr or ""
        kind = ServerError if _SERVER_ERROR_RE.search(stderr) else IntegrityError
        raise kind(f"{what}: gh exited {proc.returncode}: {stderr[:200]}")
    return proc.stdout


def _request(argv: list[str]) -> str:
    """One request through the seam, asked again after a server error."""
    attempt = 1
    while True:
        try:
            return _gh(argv)
        except ServerError as exc:
            if attempt > len(RETRY_WAITS):
                raise IntegrityError(f"{exc} (gave up after {attempt} attempts)") from exc
            _sleep(RETRY_WAITS[attempt - 1])
            attempt += 1


def _loads(what: str, text: str) -> object:
    try:
        return json.loads(text)
    except ValueError as exc:
        raise IntegrityError(f"{what}: output was not JSON ({exc})") from exc


def _rest_argv(path: str, params: dict, flags: tuple = ()) -> list[str]:
    argv = ["api", "-X", "GET", path, *flags]
    for key, value in params.items():
        argv += ["-f", f"{key}={value}"]
    return argv


def _object_list(what: str, value: object) -> list[dict]:
    if not isinstance(value, list) or not all(isinstance(v, dict) for v in value):
        raise IntegrityError(f"{what}: expected a list of objects")
    return value


def _with_headers(what: str, text: str) -> tuple[list[tuple[str, str]], str]:
    """Split what ``gh api -i`` prints into (lower-cased header name, value) pairs and the body.

    The first line is the status line; headers end at the first empty line.
    """
    parts = re.split(r"\r?\n\r?\n", text, maxsplit=1)
    if len(parts) != 2 or not parts[0].startswith("HTTP/"):
        raise IntegrityError(f"{what}: the response has no HTTP headers")
    lines = (line.partition(":") for line in parts[0].splitlines()[1:])
    return [(name.strip().lower(), value.strip()) for name, colon, value in lines if colon], parts[1]


def _header(headers: list, name: str) -> list[str]:
    return [value for key, value in headers if key == name]


def _next_url(what: str, headers: list) -> str | None:
    """The rel="next" URL of the Link header, or None on the last page."""
    links = _header(headers, "link")
    if not links:
        return None
    value = ", ".join(links)
    entries = _LINK_RE.findall(value)
    if not value.startswith("<") or not entries:
        raise IntegrityError(f"{what}: the Link header cannot be read")
    following = {url for url, params in entries if _REL_NEXT_RE.search(params)}
    if len(following) > 1:
        raise IntegrityError(f"{what}: the Link header names two next pages")
    if not following:
        return None
    url = following.pop()
    if not url.startswith(API_PREFIX):
        raise IntegrityError(f"{what}: the next link points away from the GitHub API: {url[:200]}")
    return url


def _rest_pass(path: str, params: dict) -> tuple[list[dict], int]:
    """One read of a list, page by page: (items, number of pages)."""
    argv = _rest_argv(path, {**params, "per_page": PAGE_SIZE}, ("-i",))
    items: list[dict] = []
    followed: set[str] = set()
    pages = 0
    while True:
        headers, body = _with_headers(path, _request(argv))
        items.extend(_object_list(path, _loads(path, body)))
        pages += 1
        url = _next_url(path, headers)
        if url is None:
            return items, pages
        if url in followed:
            raise IntegrityError(f"{path}: the next link repeats: {url[:200]}")
        followed.add(url)
        argv = _rest_argv(url, {}, ("-i",))


def _rest_all(path: str, params: dict | None = None) -> list[dict]:
    """Every item of a list endpoint; the caller must drop repeats.

    An item deleted from a page already read can pull a later one back past the reader. A list of
    more than one page is therefore read again and both reads are returned.
    """
    items, pages = _rest_pass(path, params or {})
    if pages > 1:
        items += _rest_pass(path, params or {})[0]
    return items


def _graphql(query: str, variables: dict) -> dict:
    """Send one GraphQL query and return its ``data`` object."""
    if not query.startswith("query "):
        raise IntegrityError("api graphql: only queries are sent")
    argv = ["api", "graphql", "-f", f"query={query}"]
    for key, value in variables.items():
        if value is not None:
            argv += ["-f", f"{key}={value}"]
    body = _loads("api graphql", _request(argv))
    if not isinstance(body, dict):
        raise IntegrityError("api graphql: response is not an object")
    if body.get("errors"):
        raise IntegrityError(f"api graphql: errors: {json.dumps(body['errors'])[:200]}")
    if not isinstance(body.get("data"), dict):
        raise IntegrityError("api graphql: response has no data object")
    return body["data"]


# ───────────────────────────── field checks ─────────────────────────────

def parse_ts(value: str) -> datetime:
    return datetime.strptime(value, _TS_FORMAT).replace(tzinfo=timezone.utc)


def fmt_ts(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).strftime(_TS_FORMAT)


def _field(what: str, obj: object, key: str, kind: type = str):
    if not isinstance(obj, dict) or not isinstance(obj.get(key), kind):
        raise IntegrityError(f"{what}: an item has no usable {key!r}")
    return obj[key]


def _time(what: str, obj: dict, key: str) -> datetime:
    raw = _field(what, obj, key)
    try:
        return parse_ts(raw)
    except ValueError as exc:
        raise IntegrityError(f"{what}: {key!r} is not a timestamp ({exc})") from exc


def _text(what: str, obj: dict, key: str) -> str:
    if key in obj and obj[key] is None:
        return ""
    return _field(what, obj, key)


def _account(what: str, obj: dict, key: str, type_key: str) -> tuple[str | None, bool]:
    """(login, is_bot); login None for a deleted account. GraphQL bot logins get the REST suffix."""
    if key in obj and obj[key] is None:
        return None, False
    account = _field(what, obj, key, dict)
    login = _field(what, account, "login")
    is_bot = _field(what, account, type_key) == "Bot"
    if is_bot and not login.endswith("[bot]"):
        login += "[bot]"
    return login, is_bot


def clean(text: str) -> str:
    """One line with no control, format, surrogate or separator characters."""
    out = []
    for ch in text:
        if ch in "\t\n\v\f\r\x85  ":
            out.append(" ")
        elif unicodedata.category(ch) not in ("Cc", "Cf", "Cs", "Zl", "Zp"):
            out.append(ch)
    return " ".join("".join(out).split())


# ───────────────────────────── collection ─────────────────────────────

@dataclass
class Item:
    kind: str
    login: str | None
    is_bot: bool
    created: datetime
    url: str
    text: str
    mark: str = ""


@dataclass
class Tally:
    read: int = 0
    outside: list = field(default_factory=list)
    bots: list = field(default_factory=list)
    seen: set = field(default_factory=set)

    def add(self, key: str, item: Item, listed: bool, team: frozenset) -> None:
        """Count one item read; list it if it is in the window and not by the team."""
        if key in self.seen:
            return
        self.seen.add(key)
        self.read += 1
        if not listed or (item.login is not None and item.login.lower() in team):
            return
        (self.bots if item.is_bot else self.outside).append(item)


def _rest_item(what: str, raw: dict, kind: str, created_key: str, text_key: str) -> Item:
    login, is_bot = _account(what, raw, "user", "type")
    return Item(kind, login, is_bot, _time(what, raw, created_key), _field(what, raw, "html_url"),
                _text(what, raw, text_key))


def _read_issues(repo: str, start: datetime, team: frozenset) -> dict:
    path = f"repos/{repo}/issues"
    out = {"issues": Tally(), "pull requests": Tally()}
    for raw in _rest_all(path, {"state": "all", "since": fmt_ts(start), "sort": "created",
                                "direction": "asc"}):
        is_pr = "pull_request" in raw
        item = _rest_item(path, raw, "pull request" if is_pr else "issue", "created_at", "title")
        out["pull requests" if is_pr else "issues"].add(item.url, item, item.created >= start, team)
    return out


def _read_comments(path: str, kind: str, params: dict, start: datetime, team: frozenset) -> Tally:
    tally = Tally()
    for raw in _rest_all(path, params):
        item = _rest_item(path, raw, kind, "created_at", "body")
        updated = _time(path, raw, "updated_at")
        earlier = item.created < start
        item.mark = UPDATED_MARK if earlier else ""
        tally.add(item.url, item, not earlier or updated >= start, team)
    return tally


def _updated_pulls(repo: str, start: datetime) -> list[int]:
    """Numbers of every pull request updated at or after start, newest update first."""
    path = f"repos/{repo}/pulls"
    found: dict[int, None] = {}

    def walk() -> None:
        page = 1
        while True:
            params = {"state": "all", "sort": "updated", "direction": "desc",
                      "per_page": PAGE_SIZE, "page": page}
            rows = _object_list(path, _loads(path, _request(_rest_argv(path, params))))
            if not rows:
                return
            past_window = False
            for raw in rows:
                number = _field(path, raw, "number", int)
                if _time(path, raw, "updated_at") < start:
                    past_window = True
                else:
                    found[number] = None
            if past_window:
                return
            page += 1

    walk()
    # Read again: a pull request updated during the walk jumps to the front, behind the pages
    # already read, and one removed from a page already read pulls a later one back past the reader.
    walk()
    return list(found)


def _read_reviews(repo: str, start: datetime, team: frozenset) -> Tally:
    tally = Tally()
    for number in _updated_pulls(repo, start):
        path = f"repos/{repo}/pulls/{number}/reviews"
        for raw in _rest_all(path):
            state = _field(path, raw, "state")
            url = _field(path, raw, "html_url")
            if state == "PENDING":
                if url not in tally.seen:
                    tally.seen.add(url)
                    tally.read += 1
                continue
            item = _rest_item(path, raw, f"review {clean(state)}", "submitted_at", "body")
            tally.add(url, item, item.created >= start, team)
    return tally


def _nodes(what: str, first: object, fetch_after):
    """Yield every node of a GraphQL connection, following ``hasNextPage`` to the end."""
    connection, cursors = first, set()
    while True:
        info = _field(what, connection, "pageInfo", dict)
        has_next = _field(what, info, "hasNextPage", bool)
        yield from _object_list(what, _field(what, connection, "nodes", list))
        if not has_next:
            return
        cursor = _field(what, info, "endCursor")
        if not cursor or cursor in cursors:
            raise IntegrityError(f"{what}: the page cursor did not advance")
        cursors.add(cursor)
        connection = fetch_after(cursor)


def _node_connection(query: str, ident: str, name: str):
    def fetch(after: str):
        node = _field("api graphql", _graphql(query, {"id": ident, "after": after}), "node", dict)
        return _field("api graphql", node, name, dict)
    return fetch


def _graph_item(what: str, raw: dict, kind: str, text_key: str) -> Item:
    login, is_bot = _account(what, raw, "author", "__typename")
    return Item(kind, login, is_bot, _time(what, raw, "createdAt"), _field(what, raw, "url"),
                _text(what, raw, text_key))


def _add_comment(tally: Tally, what: str, raw: dict, kind: str, start: datetime,
                 team: frozenset) -> None:
    item = _graph_item(what, raw, kind, "body")
    earlier = item.created < start
    item.mark = "edited" if earlier else ""
    if "lastEditedAt" not in raw:
        raise IntegrityError(f"{what}: an item has no 'lastEditedAt'")
    listed = not earlier or (raw["lastEditedAt"] is not None
                                 and _time(what, raw, "lastEditedAt") >= start)
    tally.add(item.url, item, listed, team)


def _read_discussions(repo: str, start: datetime, team: frozenset) -> dict | None:
    """The three discussion tallies, or None when the repository has discussions turned off."""
    what = "api graphql"
    owner, name = repo.split("/", 1)

    def repository(after):
        data = _graphql(_Q_DISCUSSIONS, {"owner": owner, "name": name, "after": after})
        return _field(what, data, "repository", dict)

    first = repository(None)
    if not _field(what, first, "hasDiscussionsEnabled", bool):
        return None
    discussions, comments, replies = Tally(), Tally(), Tally()
    for disc in _nodes(what, _field(what, first, "discussions", dict),
                       lambda after: _field(what, repository(after), "discussions", dict)):
        item = _graph_item(what, disc, "discussion", "title")
        discussions.add(item.url, item, item.created >= start, team)
        more = _node_connection(_Q_COMMENTS, _field(what, disc, "id"), "comments")
        for comment in _nodes(what, _field(what, disc, "comments", dict), more):
            _add_comment(comments, what, comment, "discussion comment", start, team)
            more_replies = _node_connection(_Q_REPLIES, _field(what, comment, "id"), "replies")
            for reply in _nodes(what, _field(what, comment, "replies", dict), more_replies):
                _add_comment(replies, what, reply, "discussion reply", start, team)
    return dict(zip(DISCUSSION_SOURCES, (discussions, comments, replies)))


def collect_repo(repo: str, start: datetime, team: frozenset) -> dict:
    """Map each source name to a Tally, an IntegrityError, or None (discussions turned off)."""
    since = {"since": fmt_ts(start), "sort": "created", "direction": "asc"}
    readers = [
        (("issues", "pull requests"), lambda: _read_issues(repo, start, team)),
        (("issue comments",), lambda: {"issue comments": _read_comments(
            f"repos/{repo}/issues/comments", "issue comment", since, start, team)}),
        (("review comments",), lambda: {"review comments": _read_comments(
            f"repos/{repo}/pulls/comments", "review comment", since, start, team)}),
        (("reviews",), lambda: {"reviews": _read_reviews(repo, start, team)}),
        (("commit comments",), lambda: {"commit comments": _read_comments(
            f"repos/{repo}/comments", "commit comment", {}, start, team)}),
        (DISCUSSION_SOURCES, lambda: _read_discussions(repo, start, team)),
    ]
    results: dict = {}
    for names, read in readers:
        try:
            got = read()
        except IntegrityError as exc:
            got = {name: exc for name in names}
        results.update(got if got is not None else {name: None for name in names})
    return results


def read_user() -> tuple[str, datetime]:
    """(login of the authenticated account, GitHub's time from the Date header of that response)."""
    headers, body = _with_headers("user", _request(_rest_argv("user", {}, ("-i",))))
    dates = _header(headers, "date")
    if len(dates) != 1:
        raise IntegrityError(f"user: expected one Date header, found {len(dates)}")
    try:
        when = parsedate_to_datetime(dates[0])
    except (TypeError, ValueError, OverflowError) as exc:
        raise IntegrityError(f"user: the Date header cannot be read ({exc})") from exc
    if when.tzinfo is None:
        raise IntegrityError(f"user: the Date header {clean(dates[0])!r} names no time zone")
    login = _field("user", _loads("user", body), "login")
    return login, when.astimezone(timezone.utc).replace(microsecond=0)


def read_team(org: str, also: list[str]) -> tuple[frozenset, int, datetime]:
    """(lower-cased team logins, number of organization members, GitHub's time).

    Refuses a member list that may be partial.
    """
    path = f"orgs/{org}/members"
    members = {_field(path, m, "login").lower() for m in _rest_all(path)}
    if not members:
        raise IntegrityError(f"{path}: the member list is empty")
    me, github_now = read_user()
    if me.lower() not in members:
        raise IntegrityError(f"{path}: the member list does not contain the authenticated account "
                             f"{clean(me)}, so it may be only the public part")
    return frozenset(members | {login.lower() for login in also}), len(members), github_now


# ───────────────────────────── rendering ─────────────────────────────

def _item_line(item: Item) -> str:
    kind = item.kind + (f" ({item.mark})" if item.mark else "")
    login = "ghost" if item.login is None else clean(item.login)
    return (f"  - {kind} | {login} | {fmt_ts(item.created)} | {clean(item.url)} | "
            f"{clean(item.text)[:TEXT_LIMIT]}")


def _grouped(results: dict, attr: str) -> list[str]:
    out: list[str] = []
    for repo, sources in results.items():
        items = [item for tally in sources.values() if isinstance(tally, Tally)
                 for item in getattr(tally, attr)]
        if items:
            out.append(f"{repo} ({len(items)})")
            out += [_item_line(item) for item in sorted(items, key=lambda i: (i.created, i.url))]
    return out or ["(none)"]


def failed_sources(results: dict) -> int:
    return sum(isinstance(got, IntegrityError) for sources in results.values()
               for got in sources.values())


def render(org: str, now: datetime, team_size: int, members: int, results: dict,
           starts: dict, notes: list[str]) -> str:
    out = [f"Outside watch: org={org} now={fmt_ts(now)}",
           f"Team: {team_size} logins ({members} organization members, "
           f"{team_size - members} more from --also-team)",
           f"Repositories: {len(results)}; sources not read: {failed_sources(results)}",
           *notes,
           "", "== COUNTS =="]
    for repo, sources in results.items():
        out.append(f"{repo} window start: {fmt_ts(starts[repo])}")
        for name in REPO_SOURCES:
            got = sources[name]
            if isinstance(got, IntegrityError):
                out.append(f"ERROR {repo} {name}: {clean(str(got))}")
            elif got is not None:
                out.append(f"{repo} {name}: read {got.read}, outside {len(got.outside)}, "
                           f"bots {len(got.bots)}")
        if all(sources[name] is None for name in DISCUSSION_SOURCES):
            out.append(f"{repo} discussions: off")
    out += ["", "== OUTSIDE ITEMS ==", *_grouped(results, "outside"),
            "", "== BOTS ==", *_grouped(results, "bots")]
    return "\n".join(out) + "\n"


# ───────────────────────────── files ─────────────────────────────

def _lines(path: str) -> list[str]:
    text = Path(path).read_text(encoding="utf-8")
    return [entry for line in text.splitlines() if (entry := line.split("#", 1)[0].strip())]


def _read_list(parser: argparse.ArgumentParser, flag: str, path: str, pattern: re.Pattern) -> list[str]:
    try:
        entries = _lines(path)
    except (OSError, UnicodeError) as exc:
        parser.error(f"{flag}: cannot read {path} ({exc})")
    for entry in entries:
        if not pattern.match(entry):
            parser.error(f"{flag}: malformed line {entry!r} in {path}")
    return entries


def _unique_keys(pairs: list) -> dict:
    if len({key for key, _ in pairs}) != len(pairs):
        raise ValueError("a key appears twice")
    return dict(pairs)


def _require_distinct(parser: argparse.ArgumentParser, files: dict) -> None:
    """Refuse two flags naming one file: writing the report or the cursor would destroy the other."""
    seen: dict[str, str] = {}
    for flag, path in files.items():
        if path is None:
            continue
        other = seen.setdefault(os.path.realpath(path), flag)
        if other != flag:
            parser.error("--report, --cursor, --repos and --also-team must name distinct files; "
                         f"{other} and {flag} name the same one")


def read_cursors(path: str) -> dict[str, str]:
    """The cursor file's entries, repository -> timestamp, spelled as in the file."""
    try:
        body = json.loads(Path(path).read_text(encoding="utf-8"), object_pairs_hook=_unique_keys)
        if not isinstance(body, dict) or set(body) != {"repos"} or not isinstance(body["repos"], dict):
            raise ValueError('it is not {"repos": {...}}')
        entries = body["repos"]
        if len({repo.lower() for repo in entries}) != len(entries):
            raise ValueError("a repository appears twice")
        for repo in entries:
            if not _REPO_RE.match(repo):
                raise ValueError(f"{repo!r} is not owner/name")
            _time(repo, entries, repo)
    except (OSError, ValueError, IntegrityError) as exc:
        raise IntegrityError(f"cursor {path} cannot be read ({exc}); it is left as it is") from exc
    return entries


def _write_atomic(path: str, text: str) -> None:
    # The file ends 0600 on every write, on purpose: the cursor is one seat's saved reading
    # position and only this tool reads it. The report is written here too, so it is 0600 as well.
    target = Path(path)
    try:
        fd, tmp = tempfile.mkstemp(dir=target.parent, prefix=f".{target.name}.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(text)
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(tmp, target)
        finally:
            if os.path.exists(tmp):
                os.unlink(tmp)
    except OSError as exc:
        raise IntegrityError(f"cannot write {path} ({exc})") from exc


# ───────────────────────────── outside: command line ─────────────────────────────

def _parse_now(value: str) -> datetime:
    try:
        return parse_ts(value)
    except ValueError:
        raise argparse.ArgumentTypeError(f"{value!r} is not YYYY-MM-DDTHH:MM:SSZ")


def _parse_days(value: str) -> int:
    if not value.isdecimal() or not 1 <= int(value) <= MAX_LOOKBACK_DAYS:
        raise argparse.ArgumentTypeError(f"{value!r} is not a number of days from 1 to {MAX_LOOKBACK_DAYS}")
    return int(value)


def outside_main(argv: list[str]) -> int:
    parser = argparse.ArgumentParser(
        prog="repo_watch.py outside",
        description="Read-only list of what accounts outside the team wrote in a set of repositories.",
        epilog=OUTSIDE_NOTES, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--repos", required=True, help="file with one owner/name per line")
    parser.add_argument("--org", required=True, help="organization whose members are the team")
    parser.add_argument("--also-team", help="file with further team logins, one per line")
    parser.add_argument("--cursor", required=True,
                        help="file holding, per repository, the start of the next window")
    parser.add_argument("--report", required=True, help="file the report is written to")
    parser.add_argument("--lookback-days", type=_parse_days, help="start N days before now")
    parser.add_argument("--now", type=_parse_now, help="YYYY-MM-DDTHH:MM:SSZ (default: current UTC time)")
    parser.add_argument("--no-advance", action="store_true", help="leave the cursor as it is")
    args = parser.parse_args(argv)

    if not _ORG_RE.match(args.org):
        parser.error(f"--org: {args.org!r} is not an organization name")
    _require_distinct(parser, {"--report": args.report, "--cursor": args.cursor,
                               "--repos": args.repos, "--also-team": args.also_team})
    repos = _read_list(parser, "--repos", args.repos, _REPO_RE)
    if not repos:
        parser.error(f"--repos: {args.repos} names no repository")
    repos = list({repo.lower(): repo for repo in repos}.values())
    also = _read_list(parser, "--also-team", args.also_team, _LOGIN_RE) if args.also_team else []

    now = args.now or datetime.now(timezone.utc).replace(microsecond=0)
    try:
        # An existing cursor file is checked even when --lookback-days overrides it.
        entries = read_cursors(args.cursor) if os.path.lexists(args.cursor) else {}
        spelled = {repo.lower(): repo for repo in entries}
        keys = {repo: spelled.get(repo.lower()) for repo in repos}
        missing = [repo for repo, key in keys.items() if key is None]
        if missing and args.lookback_days is None:
            parser.error(f"no entry in cursor {args.cursor} for {', '.join(missing)}; "
                         "give --lookback-days")
        team, members, github_now = read_team(args.org, also)
        clock = min(now, github_now)
        starts, held, notes = {}, set(), []
        if args.now is None and abs((now - github_now).total_seconds()) > CLOCK_TOLERANCE_SECONDS:
            notes.append(f"clocks differ: this host says {fmt_ts(now)}, GitHub says "
                         f"{fmt_ts(github_now)}; the earlier is used")
        for repo, key in keys.items():
            entry = None if key is None else parse_ts(entries[key])
            if entry is not None and entry > max(now, github_now):
                parser.error(f"the cursor entry for {repo} ({fmt_ts(entry)}) is later than both "
                             f"now ({fmt_ts(now)}) and GitHub's time ({fmt_ts(github_now)})")
            starts[repo] = (entry if args.lookback_days is None
                            else clock - timedelta(days=args.lookback_days))
            # Moving an entry past a window that began after it would skip what lies between.
            if entry is not None and starts[repo] > entry:
                held.add(repo)
                notes.append(f"cursor not moved: {repo}: the window starts {fmt_ts(starts[repo])}, "
                             f"later than its cursor {fmt_ts(entry)}")
        results = {repo: collect_repo(repo, starts[repo], team) for repo in repos}
        text = render(args.org, now, len(team), members, results, starts, notes)
        _write_atomic(args.report, text)
        try:
            sys.stdout.write(text)
            sys.stdout.flush()
        except (OSError, UnicodeError) as exc:
            raise IntegrityError(f"cannot write the report to standard output ({exc})") from exc
        failed = failed_sources(results)
        if failed:
            raise IntegrityError(f"{failed} source(s) could not be read; no cursor entry was moved")
        if not args.no_advance:
            value = fmt_ts(clock - timedelta(seconds=CURSOR_OVERLAP_SECONDS))
            moved = {keys[repo] or repo: value for repo in repos if repo not in held}
            if moved:
                body = {"repos": {**entries, **moved}}
                _write_atomic(args.cursor, json.dumps(body, indent=2, sort_keys=True) + "\n")
    except IntegrityError as exc:
        print(f"ERROR: {clean(str(exc))}", file=sys.stderr)
        return 3
    return 0


# ───────────────────────────── dispatch ─────────────────────────────

def load_triage():
    """The ``triage`` implementation, loaded from the file beside this one (source or installed)."""
    path = Path(__file__).resolve().with_name("_repo_watch_triage.py")
    name = "_repo_watch_triage_impl"
    module = sys.modules.get(name)
    if module is None or Path(module.__file__) != path:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # before exec_module: dataclasses resolve their module here
        spec.loader.exec_module(module)
    return module


def load_feedback():
    """The ``feedback-draft`` and ``feedback-seen`` implementation, loaded from the file beside this one."""
    path = Path(__file__).resolve().with_name("_repo_watch_feedback.py")
    name = "_repo_watch_feedback_impl"
    module = sys.modules.get(name)
    if module is None or Path(module.__file__) != path:
        spec = importlib.util.spec_from_file_location(name, path)
        module = importlib.util.module_from_spec(spec)
        sys.modules[name] = module  # before exec_module: dataclasses resolve their module here
        spec.loader.exec_module(module)
    return module


def main(argv: list[str] | None = None) -> int:
    argv = sys.argv[1:] if argv is None else list(argv)
    command, rest = (argv[0], argv[1:]) if argv else (None, [])
    if command in ("-h", "--help"):
        print(__doc__, end="")
        return 0
    if command == "outside":
        return outside_main(rest)
    if command == "triage":
        return load_triage().main(rest)
    if command == "feedback-draft":
        return load_feedback().draft_main(rest)
    if command == "feedback-seen":
        return load_feedback().seen_main(rest)
    problem = "no subcommand" if command is None else f"unknown subcommand {command!r}"
    print(f"repo_watch.py: {problem}; use outside, triage, feedback-draft or feedback-seen (see --help)", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(main())
