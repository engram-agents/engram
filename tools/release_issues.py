#!/usr/bin/env python3
"""Issues close at the release, not at the merge into dev (amendment A3, section 1). One file; each repository copies it unchanged.

A PR into `dev` carries no GitHub closing keyword (close/fix/resolve and their forms, followed by an issue number) in its body, its title or
any of its commit messages. It names what it fixes with a trailer line that holds no closing word: `Addresses at release: #N` (several
numbers, or `OWNER/REPO#N`, may follow on the same line). The release PR then carries the closing lines, which this script collects.

    release_issues.py collect PREV_TAG DEV_COMMIT [--repo OWNER/REPO] [--bodies FILE.json]
    release_issues.py check [--title TEXT] [--body-file F] [--commits-file F]
    release_issues.py trailer --body-file F
    release_issues.py --selftest

collect   Lists the PRs merged into dev between the two (read from the `(#N)` suffix of each squash commit's first line in
          PREV_TAG..DEV_COMMIT), reads each PR's body for its `Addresses at release:` lines, and prints two sections:
          `## Issues closed by this release` (one `Closes #N.` line per issue, with the PRs that fixed it) and, beneath it,
          `## Closing keywords in commit messages (reconcile before merging)`: every closing keyword with an issue number found in a
          commit message of the range, each marked as in the first list or NOT in it. The release seat reconciles that second list before
          the release PR merges: each entry is either in the first list or removed. PR bodies come from `gh api` (needs --repo and a
          signed-in gh) or, with --bodies, from a JSON file {"<number>": {"title": "...", "body": "..."}}; a PR number missing from that
          file is an error, never skipped.
check     Exit 1, one line per finding, when the title, the body or a commit message carries a closing keyword followed by an issue number,
          or when the body (outside code spans and fences) holds `Addresses at release:` and an issue reference on a line where it is not the start
          of the line (`Part of #5. Addresses at release: #5`, `- Addresses at release: #5`): the trailer is read only at line start, so that line
          names nothing. The finding quotes the line and says to put the trailer on its own line. Only the body is scanned for this.
          The body is read without its code spans and fenced blocks: GitHub fires nothing there. The title and every commit message are read
          as written: they become commit messages (a squash takes the title; a merge commit carries it), and GitHub fires on a keyword
          inside backticks in a commit message. (Measured 2026-12-02 on a private throwaway repository, one merge commit: a body span and a
          body fence did not close their issue; a commit message span and a title span, through the merge commit's message, did.)
          The forms, measured the same way (PR body, one merge commit, a private throwaway repository): a space before the colon (`Fixes : #12`)
          and a comma list (`closes #15, #20`, both close) DO close, so both are flagged; bold (`**Closes** #9`), italic, `Closes [#11](url)`, a
          no-break space, a line break before the number, `GH-17` and `fixes#18` did NOT close, so they are not flagged. Commit-message forms
          other than plain and code spans were not measured. Commit messages come
          one per record, records separated by a line of `----`.
trailer   Prints the issue numbers a PR body names with `Addresses at release:`, one per line, in order, each once.

Exit status: 0 ok; 1 `check` found a closing keyword; 2 usage error or something could not be read; 4 --selftest failed.

CONTRACT (cases, prefix RI-; --selftest plants a small git repository with two tags and runs them)
 RI-COLLECT   Three PRs between the tags, one naming two issues, one naming none, one repeating an issue another names: each issue is printed
              once as `Closes #N. (fixed by #A, #B)`, PRs in the order merged.
 RI-BEFORE    A PR merged before the previous tag is not listed.
 RI-SECOND    A commit message in the range with a closing keyword and a number is in the second list, marked `in the list above` or `NOT in the list above`.
 RI-TRAILER   The trailer is read case-insensitively, on any line, several numbers and `OWNER/REPO#N` allowed; `Addresses #5`, `Fixes #5`
              and `Addresses at release: none` name nothing.
 RI-KEYWORD   (The measured forms above are cells too: the ones that closed are found, the ones that did not are not.)
 RI-KEYWORD   Each of close, closes, closed, fix, fixes, fixed, resolve, resolves, resolved, in any letter case, with an optional colon, followed by
              `#N`, `OWNER/REPO#N` or an issue URL, is found; `disclose #5`, `closes the loop`, `Addresses at release: #5` are not.
 RI-CODE      A keyword inside an inline code span or a fenced block of a body is not read; in a title or a commit message it is, backticks or not. Stripping is linear, fences and spans (65,000 characters of backticks, or of fence-opener lines, take no time); a span never crosses a blank line.
 RI-MISSING   A PR number absent from --bodies is an error (exit 2) that names it.
 RI-CHECK     `check` exits 0 on a clean PR and 1, naming where (title, body, commit N), on a dirty one; it also finds a trailer written mid-line (RI-MIDLINE).
 RI-MIDLINE   A body line (outside code spans and fences, CRLF or LF) with `Addresses at release:` and an issue reference where TRAILER does not match is a finding that quotes
              the line and says to put the trailer on its own line, one per line; a trailer on its own line (indent allowed), `Addresses at release: none`, the phrase in a
              code span or fence, and a title or commit message are not. `- `, `> ` and a code span before the phrase are reported. TRAILER, trailer_issues, collect and label do not change.
 RI-LABEL     The label step of fixed-in-dev.yml, run with a stub `gh`: labels the named issues of this repository (any letter case of the repository), notices another repository's,
              goes red when one issue cannot be labelled while the others are still tried, passes on no trailer or a fenced example.
 RI-EMPTY     A range with no commit is an error (exit 2), not an empty list; a commit with no `(#N)` is counted and named; a PR number two commits carry is listed once.
 RI-WORKFLOWS fixed-in-dev.yml (copied unchanged by every repository) exists, runs only for merged pull requests into dev, checks out base.ref, names this script, and
              puts a `${{ }}` expression only as the whole value of a YAML key. Whatever workflow runs `release_issues.py check` (each repository writes its own)
              runs for pull requests (no filter, or a `branches:` filter that names dev; not `branches-ignore` or `paths`), holds no `${{ }}` expression anywhere in the run: value that
              holds the call (a block scalar or an inline value; the call must sit in such a value), and has no pull_request_target trigger in any spelling.
"""

import sys
if sys.version_info[:2] < (3, 12):
    raise SystemExit("release_issues.py: needs Python 3.12 or newer (tested with 3.12); this is %d.%d.%d at %s" % (sys.version_info[0], sys.version_info[1], sys.version_info[2], sys.executable))

import argparse
import json
import os
import re
import subprocess
import tempfile
from pathlib import Path

REF = r"(?:https://github\.com/[\w.-]+/[\w.-]+/issues/\d+|(?:[\w.-]+/[\w.-]+)?#\d+)"
# A keyword, an optional colon (a space before it is allowed: measured), then one reference or a comma list of them (GitHub closes every one: measured).
KEYWORD = re.compile(r"\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\b(?:[ \t]*:[ \t]*|[ \t]+)(" + REF + r"(?:[ \t]*,[ \t]*" + REF + ")*)", re.IGNORECASE)
TRAILER = re.compile(r"^[ \t]*Addresses at release:[ \t]*(.*)$", re.IGNORECASE | re.MULTILINE)
class Unreadable(Exception):
    """Something could not be read or run: one line on stderr and exit status 2, never a pass and never a finding."""


ISSUE = re.compile(r"(?<![\w./-])(?:[\w.-]+/[\w.-]+)?#\d+")
SQUASH = re.compile(r"\(#(\d+)\)\s*$")


def cut_fences(text):
    """text with fenced blocks cut out, in linear time. A fence opens on a line that starts (after 0-3 spaces) with 3 or more backticks or tildes
    and closes on a later line of the SAME character that is at least as long and has nothing after it but spaces (CommonMark); an opener with no
    closer after it is not a fence (the keyword stays visible: the safe side). A suffix maximum of the closers' lengths says in O(1) whether a
    closer exists, and the lines inside a fence are skipped once, so no input is scanned twice."""
    lines = (text or "").replace("\r\n", "\n").replace("\r", "\n").split("\n")
    closer = [None] * len(lines)
    for n, l in enumerate(lines):
        m = re.fullmatch(r" {0,3}(`{3,}|~{3,})[ \t]*", l)
        if m:
            closer[n] = (m.group(1)[0], len(m.group(1)))
    best = {"`": [0] * (len(lines) + 1), "~": [0] * (len(lines) + 1)}      # best[c][n]: the longest closer of character c on a line >= n
    for n in range(len(lines) - 1, -1, -1):
        for c in "`~":
            best[c][n] = max(best[c][n + 1], closer[n][1] if closer[n] and closer[n][0] == c else 0)
    out, n = [], 0
    while n < len(lines):
        m = re.match(r" {0,3}(`{3,}|~{3,})(.*)$", lines[n])
        if m and m.group(1)[0] == "`" and "`" in m.group(2):
            m = None                               # a backtick fence's info string holds no backtick: this line is a code span, not an opener
        if m and best[m.group(1)[0]][n + 1] >= len(m.group(1)):
            c, ln = m.group(1)[0], len(m.group(1))
            k = n + 1
            while not (closer[k] and closer[k][0] == c and closer[k][1] >= ln):
                k += 1
            out.append(" ")
            n = k + 1
            continue
        out.append(lines[n])
        n += 1
    return "\n".join(out)


def cut_spans(paragraph, fill=" "):
    """paragraph with inline code spans cut out: a backtick run is closed by the next run of the same length (CommonMark); a table built from the
    right finds it, so no input makes it backtrack."""
    runs = [(m.start(), m.end()) for m in re.finditer(r"`+", paragraph)]
    nxt, seen = [None] * len(runs), {}
    for i in range(len(runs) - 1, -1, -1):
        nxt[i] = seen.get(runs[i][1] - runs[i][0])
        seen[runs[i][1] - runs[i][0]] = i
    out, pos, i = [], 0, 0
    while i < len(runs):
        j = nxt[i]
        if j is None:
            i += 1
        else:
            out.append(paragraph[pos:runs[i][0]]); out.append(fill); pos = runs[j][1]; i = j + 1
    return "".join(out) + paragraph[pos:]


def without_code(text, fill=" "):
    """text with fenced blocks and inline code spans cut out. Linear throughout. A span never crosses a blank line (CommonMark: it lives inside
    one paragraph), so a stray backtick cannot hide a keyword in a later paragraph."""
    return "\n\n".join(cut_spans(par, fill) for par in re.split(r"\n[ \t]*\n", cut_fences(text)))


def without_fences(text):
    """A fenced block is an example, not a trailer, so the trailer is looked for outside fences."""
    return cut_fences(text)


def keywords(text):
    """The closing references in text, as written, in order."""
    return [m.group(0).strip() for m in KEYWORD.finditer(text or "")]


def trailer_issues(body):
    seen = []
    for m in TRAILER.finditer(without_fences(body)):
        for ref in ISSUE.findall(m.group(1)):
            if ref not in seen:
                seen.append(ref)
    return seen


def norm(ref, repo=None):
    """A reference as `owner/repo#N`, or `#N` when it names --repo (letter case ignored); a bare `#N` stays `#N`."""
    u = re.search(r"github\.com/([\w.-]+/[\w.-]+)/issues/(\d+)", ref)
    if u:
        ref = "%s#%s" % (u.group(1), u.group(2))
    if repo and ref.lower().startswith(repo.lower() + "#"):
        ref = ref[len(repo):]
    return ref


def git(*args, cwd=None):
    try:
        p = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    except OSError as e:
        raise Unreadable("release_issues.py: cannot run git: %s" % e)
    if p.returncode:
        raise Unreadable("release_issues.py: git %s failed: %s" % (" ".join(args), p.stderr.strip()))
    return p.stdout


def commits_between(prev, dev, cwd=None):
    """(sha, first line, whole message) of each commit of prev..dev, oldest first; one git call per commit, so no message can break the parsing."""
    shas = git("rev-list", "--reverse", "%s..%s" % (prev, dev), cwd=cwd).split()
    if not shas:
        raise Unreadable("release_issues.py: %s..%s holds no commit (PREV must be an ancestor of DEV, in that order)" % (prev, dev))
    return [(sha, git("log", "-1", "--format=%s", sha, cwd=cwd).rstrip("\n"), git("log", "-1", "--format=%B", sha, cwd=cwd)) for sha in shas]


def fetch_pr(number, repo, bodies):
    if bodies is not None:
        if str(number) not in bodies:
            raise Unreadable("release_issues.py: PR #%s is not in the --bodies file" % number)
        pr = bodies[str(number)]
        if not isinstance(pr, dict) or not isinstance(pr.get("body") or "", str):
            raise Unreadable("release_issues.py: PR #%s in the --bodies file is not {\"body\": text}" % number)
        return pr
    if not repo:
        raise Unreadable("release_issues.py: collecting needs --repo OWNER/REPO (or --bodies FILE)")
    try:
        p = subprocess.run(["gh", "api", "repos/%s/pulls/%s" % (repo, number)], capture_output=True, text=True)
    except OSError as e:
        raise Unreadable("release_issues.py: cannot run gh: %s" % e)
    if p.returncode:
        raise Unreadable("release_issues.py: could not read PR #%s of %s: %s" % (number, repo, p.stderr.strip()))
    try:
        return json.loads(p.stdout)
    except ValueError:
        raise Unreadable("release_issues.py: the reply for PR #%s of %s is not JSON" % (number, repo))


def collect(prev, dev, repo=None, bodies=None, cwd=None):
    commits = commits_between(prev, dev, cwd)
    fixed = {}          # issue -> [PR numbers]
    prs, bare = [], []
    for sha, subject, message in commits:
        m = SQUASH.search(subject)
        if not m:
            bare.append(sha[:8])
        elif int(m.group(1)) not in prs:
            prs.append(int(m.group(1)))
    for n in prs:
        for ref in (norm(r, repo) for r in trailer_issues(fetch_pr(n, repo, bodies).get("body") or "")):
            fixed.setdefault(ref, []).append(n)      # trailer_issues names each issue once per body, so a PR is listed once per issue
    lines = ["## Issues closed by this release", ""]
    for ref, by in fixed.items():
        lines.append("Closes %s. (fixed by %s)" % (ref, ", ".join("#%d" % n for n in by)))
    if not fixed:
        lines.append("(none: no PR in this range names an issue with `Addresses at release:`)")
    lines += ["", "%d PRs in %s..%s, %d name at least one issue." % (len(prs), prev, dev, len({n for by in fixed.values() for n in by}))]
    if bare:
        lines.append("%d commits in the range carry no `(#N)` and were not read for a PR: %s." % (len(bare), " ".join(bare)))
    lines += ["", "## Closing keywords in commit messages (reconcile before merging)", "",
              "(Do not paste this list into the release PR's body: it holds closing keywords. Reconcile it, then put what is left in a comment.)", ""]
    found = False
    for sha, subject, message in commits:
        for kw in keywords(message):
            found = True
            for r in re.findall(r"https://github\.com/\S+?/issues/\d+|" + ISSUE.pattern, kw):
                ref = norm(r, repo)
                lines.append("- %s \"%s\": `%s` -> %s (%s)" % (sha[:8], subject, kw, ref, "in the list above" if ref in fixed else "NOT in the list above"))
    if not found:
        lines.append("(none)")
    return "\n".join(lines) + "\n"


def midline_trailers(body):
    """The lines of a body (outside code spans and fences) that hold `Addresses at release:` and an issue reference but that TRAILER does not read,
    because the phrase is not at the start of the line (after spaces or tabs): `Part of #5. Addresses at release: #5`, `- Addresses at release: #5`,
    `> Addresses at release: #5`, `` `x` Addresses at release: #5 `` (a removed code span is marked with NUL so it still counts as text before the phrase). Such a line names nothing, so the issue is never labelled or closed. Each is returned stripped and cut at 120 characters."""
    phrase = re.compile(r"Addresses at release:[ \t]*(.*)$", re.IGNORECASE)
    out = []
    for line in without_code(body, "\x00").replace("\r\n", "\n").replace("\r", "\n").split("\n"):
        if TRAILER.match(line):
            continue
        m = phrase.search(line)
        if m and ISSUE.search(m.group(1)):
            line = line.strip().replace("\x00", "`…`")      # a removed code span was marked with NUL so it still counts as text before the phrase
            out.append(line if len(line) <= 120 else line[:117] + "...")
    return out


def check(title, body, commits):
    findings = []
    for where, text, code_ok in [("title", title, False), ("body", body, True)] + [("commit %d" % (i + 1), c, False) for i, c in enumerate(commits)]:
        for kw in keywords(without_code(text) if code_ok else text):
            findings.append("%s: closing keyword `%s`: a PR into dev names its issue with `Addresses at release: #N`" % (where, kw))
    for line in midline_trailers(body):
        findings.append("body: `Addresses at release: #N` is not at the start of a line, so it names nothing: put it on its own line (line: %s)" % line)
    return findings


def read(path):
    try:
        return Path(path).read_text(encoding="utf-8")
    except (OSError, ValueError) as e:
        raise Unreadable("release_issues.py: cannot read %s: %s" % (path, e))


def main(argv):
    ap = argparse.ArgumentParser(prog="release_issues.py", description=__doc__.split("\n")[0])
    ap.add_argument("--selftest", action="store_true")
    sub = ap.add_subparsers(dest="cmd")
    c = sub.add_parser("collect"); c.add_argument("prev"); c.add_argument("dev"); c.add_argument("--repo"); c.add_argument("--bodies")
    k = sub.add_parser("check"); k.add_argument("--title", default=""); k.add_argument("--body-file"); k.add_argument("--commits-file")
    t = sub.add_parser("trailer"); t.add_argument("--body-file", required=True)
    a = ap.parse_args(argv)
    if a.selftest:
        return selftest()
    try:
        return run(a, ap)
    except Unreadable as e:
        print(e, file=sys.stderr)
        return 2


def run(a, ap):
    if a.cmd == "collect":
        try:
            bodies = json.loads(read(a.bodies)) if a.bodies else None
        except ValueError as e:
            raise Unreadable("release_issues.py: %s is not JSON: %s" % (a.bodies, e))
        sys.stdout.write(collect(a.prev, a.dev, a.repo, bodies))
        return 0
    if a.cmd == "check":
        body = read(a.body_file) if a.body_file else ""
        commits = [x.strip("\n") for x in re.split(r"^----$", read(a.commits_file), flags=re.MULTILINE)] if a.commits_file else []
        found = check(a.title, body, commits)
        for f in found:
            print(f)
        return 1 if found else 0
    if a.cmd == "trailer":
        for ref in trailer_issues(read(a.body_file)):
            print(ref)
        return 0
    ap.print_usage(sys.stderr)
    return 2


# ---------------------------------------------------------------------------------------------------------------- self-test

def _uncommented(text):
    return "\n".join(re.sub(r"\s+#.*$", "", l) for l in (text or "").replace("\r\n", "\n").split("\n"))


def pr_branches(t):
    """What a workflow's pull_request trigger says about branches: None when it has no pull_request trigger; "" when it has one with no filter;
    the filter's text (a `branches:` line with its list items); or "!filter..." / "!unreadable..." when it is filtered another way or written in a
    form this reader does not understand (a flow mapping): never read as covering dev."""
    t = _uncommented(t)
    ls = t.split("\n")
    for n, l in enumerate(ls):
        m = re.match(r"(\s*)['\"]?pull_request['\"]?:\s*(.*)$", l)
        if m and m.group(2).strip():
            return "!unreadable: " + l.strip() if m.group(2).strip()[0] in "{[" else ""
        if m:
            found = []
            for x in ls[n + 1:]:
                if x.strip() and len(x) - len(x.lstrip()) <= len(m.group(1)):
                    break
                found.append(x)
            body = "\n".join(found)
            if re.search(r"^\s+(branches-ignore|paths|paths-ignore):", body, re.MULTILINE):
                return "!filter: " + body.strip()
            at = next((k for k, x in enumerate(found) if re.match(r"\s+branches:", x)), None)
            if at is None:
                return ""
            ind = len(found[at]) - len(found[at].lstrip())
            tail = []
            for x in found[at + 1:]:
                if x.strip() and len(x) - len(x.lstrip()) <= ind:
                    break
                if x.strip():
                    tail.append(x)
            return "\n".join([found[at]] + tail)
    if re.search(r"^\s*['\"]?on['\"]?\s*:\s*\{", t, re.MULTILINE) and re.search(r"\bpull_request\b(?!_)", t):
        return "!unreadable: flow mapping under on:"
    if re.search(r"^\s*['\"]?on['\"]?\s*:.*['\"]?\bpull_request\b(?!_)", t, re.MULTILINE) or re.search(r"^\s*-\s*['\"]?pull_request['\"]?\s*$", t, re.MULTILINE):
        return ""
    return None


def run_blocks_with(text, needle):
    """The lines of every `run:` value that contains needle: a block scalar (`|`, `>`, with a chomping or indent mark or a comment after it),
    or an inline value with its continuation lines. A block ends at the first line indented no deeper than the `run` key."""
    ls, out = text.split("\n"), []
    for n, l in enumerate(ls):
        m = re.match(r"(\s*(?:-\s+)?)run:(.*)$", l)
        if not m:
            continue
        key_col = len(m.group(1))
        rest = m.group(2)
        blk = [] if re.match(r"\s*[|>][-+0-9]*\s*(#.*)?$", rest) else [rest]
        for x in ls[n + 1:]:
            if x.strip() and len(x) - len(x.lstrip()) <= key_col:
                break
            blk.append(x)
        if any(needle in x for x in blk):
            out.append(blk)
    return out


def shell_bad_lines(text, needle):
    """Lines holding a ${{ }} expression in any run: value that holds needle (the whole value, before and after the call)."""
    return [x for blk in run_blocks_with(text, needle) for x in blk if "${{" in x]


def has_trigger(text, name):
    """Whether a workflow triggers on `name`, in any of the YAML spellings: a key (quoted or not), a list item, or an inline `on:` value."""
    q = r"['\"]?"
    t = _uncommented(text)
    return re.search(r"^\s*%s%s%s\s*:|^\s*-\s*%s%s%s\s*$|^\s*%son%s\s*:.*\b%s\b" % (q, re.escape(name), q, q, re.escape(name), q, q, q, re.escape(name)), t, re.MULTILINE) is not None


def branches_ok(filt):
    """A pull_request trigger covers dev when it has no filter, or a `branches:` filter that names dev as a whole item or word (not `dev/**`, not
    `dev-x`, not `!dev`, not in a comment)."""
    if filt is None or filt.startswith("!"):
        return False
    return filt == "" or re.search(r"(?<![\w!/.-])dev(?![\w/.-])", _uncommented(filt)) is not None


def selftest():
    failed = []

    def case(name, ok, detail=""):
        print(("PASS " if ok else "FAIL ") + name + ("" if ok else "  " + str(detail)[:300]))
        if not ok:
            failed.append(name)

    with tempfile.TemporaryDirectory(prefix="release-issues-") as d:
        env = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}

        def run(*args):
            subprocess.run(["git", *args], cwd=d, env=env, check=True, capture_output=True)

        def commit(subject, body=""):
            Path(d, "f.txt").write_text(subject + str(os.urandom(4)))
            run("add", "f.txt")
            run("commit", "-m", subject + ("\n\n" + body if body else ""))

        run("init", "-q", "-b", "dev")
        commit("old change (#9)")                       # before the previous tag
        run("tag", "v0.1.0")
        commit("first (#11)")
        commit("second (#12)", "closes #7")             # a keyword in a commit message that no trailer lists
        commit("third (#13)", "Fixes #5")               # a keyword for an issue the trailer lists
        commit("unnumbered direct commit")
        run("tag", "v0.2.0")
        bodies = {"9": {"title": "old", "body": "Addresses at release: #1"},
                  "11": {"title": "first", "body": "What.\n\nAddresses at release: #5, #6\n"},
                  "12": {"title": "second", "body": "No issue here."},
                  "13": {"title": "third", "body": "addresses at release: #5 and org/repo#8"}}
        out = collect("v0.1.0", "v0.2.0", bodies=bodies, cwd=d)
        lines = out.splitlines()
        case("RI-COLLECT three PRs, one naming two issues, one none, one repeating #5: each issue once, PRs in merge order",
             lines[:6] == ["## Issues closed by this release", "", "Closes #5. (fixed by #11, #13)", "Closes #6. (fixed by #11)", "Closes org/repo#8. (fixed by #13)", ""], lines[:6])
        case("RI-COLLECT the count line says 3 PRs and 2 that name an issue", "3 PRs in v0.1.0..v0.2.0, 2 name at least one issue." in out, out)
        case("RI-BEFORE a PR merged before the previous tag (#9, naming #1) is not listed", "#1." not in out and "#9" not in out.split("## Closing")[0], out)
        sec = out.split("## Closing keywords in commit messages (reconcile before merging)")[1]
        case("RI-SECOND `closes #7` is in the second list and NOT in the list above; `Fixes #5` is in the list above",
             re.search(r"second \(#12\)\": `closes #7` -> #7 \(NOT in the list above\)", sec) is not None and re.search(r"third \(#13\)\": `Fixes #5` -> #5 \(in the list above\)", sec) is not None, sec)
        try:
            collect("v0.1.0", "v0.2.0", bodies={"11": bodies["11"], "12": bodies["12"]}, cwd=d); gone = None
        except Unreadable as e:
            gone = str(e)
        case("RI-MISSING a PR number absent from the bodies file is an error that names it", gone is not None and "#13" in gone, gone)
    for body, want in [("Addresses at release: #5, #6", ["#5", "#6"]), ("x\nADDRESSES AT RELEASE: #5\ny\naddresses at release: #5 #7", ["#5", "#7"]),
                       ("Addresses at release: org/repo#5", ["org/repo#5"]), ("Addresses #5", []), ("Fixes #5", []), ("Addresses at release: none", []),
                       ("`Addresses at release: #5`", []), ("", []), ("an example:\n```\nAddresses at release: #5\n```\n", [])]:
        case("RI-TRAILER %r names %s" % (body, want), trailer_issues(body) == want, trailer_issues(body))
    for text in ["close #1", "Closes #1", "CLOSED #1", "fix #1", "Fixes: #1", "fixed #1", "resolve #1", "Resolves #1", "resolved  #1", "Closes org/repo#12", "fixes https://github.com/o/r/issues/3", "see below. Fixes #4"]:
        case("RI-KEYWORD %r is a closing keyword" % text, len(keywords(text)) == 1, keywords(text))
    for text in ["disclose #5", "closes the loop", "Addresses at release: #5", "closed", "fixes", "prefix #5", "resolves it, #5"]:
        case("RI-KEYWORD %r is not" % text, keywords(text) == [], keywords(text))
    case("RI-CODE a keyword in an inline code span or a fenced block of a BODY is not read (GitHub fires nothing there)", check("", "write `closes #7` like this\n```\nFixes #8\n```\nand ``a ` Closes #9`` too\n", []) == [], check("", "write `closes #7` like this\n```\nFixes #8\n```\nand ``a ` Closes #9`` too\n", []))
    case("RI-CODE a keyword inside a tilde-fenced block of a body is not read", check("", "~~~\nFixes #8\n~~~\n", []) == [])
    case("RI-CODE ... but one outside the code is: a body with a span and a plain keyword has exactly one finding", len(check("", "`closes #7` and also Fixes #8", [])) == 1)
    case("RI-CODE a keyword in a code span of a TITLE or of a COMMIT MESSAGE is read (they become commit messages; GitHub fires on backticks there)", len(check("the `Fixes #3` form", "", ["a\n\n`closes #7`"])) == 2)
    t0 = __import__("time").time(); without_code("`" * 65000 + "\n" + "``a ` " * 9000); fast = __import__("time").time() - t0
    case("RI-CODE stripping code spans is linear: 65,000 backticks and 9,000 unmatched runs take under a second", fast < 1.0, fast)
    case("RI-CODE span stripping follows CommonMark runs: a run closes only on a run of the same length", without_code("a `b` c ``d ` e`` f `g").split() == ["a", "c", "f", "`g"], without_code("a `b` c ``d ` e`` f `g"))
    # MEASURED 2026-12-02 (PR body, private throwaway repository, one merge commit): these closed their issues ...
    for text in ["Fixes : #12", "Closes : #1", "closes #15, #20", "Closes: #16"]:
        case("RI-KEYWORD %r closes on GitHub (measured), so it is a closing keyword" % text, len(keywords(text)) == 1, keywords(text))
    case("RI-KEYWORD a comma list names every issue: `closes #15, #20` gives both in the second list", [r for r in re.findall(ISSUE.pattern, keywords("closes #15, #20")[0])] == ["#15", "#20"], keywords("closes #15, #20"))
    # ... and these did NOT close (bold, italic, a link, a no-break space, a line break, GH-n, no space before the number): not keywords
    for text in ["**Closes** #9", "_Fixes_ #10", "Closes [#11](https://github.com/o/r/issues/11)", "Closes\u00a0#13", "Resolves\n#14", "Closes GH-17", "fixes#18"]:
        case("RI-KEYWORD %r did not close on GitHub (measured), so it is not flagged" % text, keywords(text) == [], keywords(text))
    for text in ["Closes\t#1", "Fixes:#1", "closes  #1"]:
        case("RI-KEYWORD %r is a closing keyword (tab, no space after the colon, two spaces)" % text, len(keywords(text)) == 1, keywords(text))
    case("RI-TRAILER a trailer inside a tilde fence, or after a fence with a lone backtick in it, is an example and names nothing / the real one after it is read",
         trailer_issues("~~~\nAddresses at release: #5\n~~~\n") == [] and trailer_issues("```\na ` b\nAddresses at release: #5\n```\nAddresses at release: #6\n") == ["#6"], trailer_issues("```\na ` b\nAddresses at release: #5\n```\nAddresses at release: #6\n"))
    with tempfile.TemporaryDirectory(prefix="release-issues-e-") as d:
        env2 = {**os.environ, "GIT_AUTHOR_NAME": "t", "GIT_AUTHOR_EMAIL": "t@example.org", "GIT_COMMITTER_NAME": "t", "GIT_COMMITTER_EMAIL": "t@example.org"}
        def run2(*args):
            subprocess.run(["git", *args], cwd=d, env=env2, check=True, capture_output=True)
        def commit2(subject):
            Path(d, "f.txt").write_text(subject + str(os.urandom(4))); run2("add", "f.txt"); run2("commit", "-m", subject)
        run2("init", "-q", "-b", "dev"); commit2("base"); run2("tag", "a"); commit2("one (#21)"); commit2("again (#21)"); commit2("direct to dev"); commit2("urlform (#22)\n\nresolves https://github.com/o/r/issues/3"); commit2("lists (#23)\n\ncloses #15, #20"); run2("tag", "b")
        out2 = collect("a", "b", bodies={"21": {"title": "t", "body": "Addresses at release: #3"}, "22": {"title": "u", "body": "none"}, "23": {"title": "v", "body": "none"}}, cwd=d)
        case("RI-EMPTY a PR number two commits carry is listed once, and a commit with no (#N) is counted and named", "Closes #3. (fixed by #21)\n" in out2 and "3 PRs in a..b" in out2 and "1 commits in the range carry no `(#N)`" in out2, out2)
        try:
            collect("b", "a", bodies={}, cwd=d); empty = None
        except Unreadable as e:
            empty = str(e)
        case("RI-SECOND a comma list in a commit message gives one line per issue (`closes #15, #20` -> #15 and #20), each NOT in the list above", "`closes #15, #20` -> #15 (NOT in the list above)" in out2 and "`closes #15, #20` -> #20 (NOT in the list above)" in out2, out2)
        case("RI-SECOND a keyword written as an issue URL of ANOTHER repository is not matched to a bare #3: NOT in the list above", "`resolves https://github.com/o/r/issues/3` -> o/r#3 (NOT in the list above)" in out2, out2)
        out3 = collect("a", "b", repo="O/R", bodies={"21": {"title": "t", "body": "Addresses at release: #3"}, "22": {"title": "u", "body": "none"}, "23": {"title": "v", "body": "none"}}, cwd=d)
        case("RI-SECOND with --repo naming that repository (any letter case) the URL form is the same issue: in the list above", "`resolves https://github.com/o/r/issues/3` -> #3 (in the list above)" in out3 and "Closes #3. (fixed by #21)" in out3, out3)
        Path(d, "bad.json").write_text("{not json")
        bj = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "collect", "a", "b", "--bodies", str(Path(d, "bad.json"))], cwd=d, capture_output=True, text=True)
        Path(d, "shape.json").write_text('{"21": "text", "22": {"body": 5}}')
        sh = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "collect", "a", "b", "--bodies", str(Path(d, "shape.json"))], cwd=d, capture_output=True, text=True)
        Path(d, "latin.txt").write_bytes(b"caf\xe9 \xff")
        nu = subprocess.run([sys.executable, "-I", str(Path(__file__).resolve()), "check", "--body-file", str(Path(d, "latin.txt"))], capture_output=True, text=True)
        case("RI-MISSING a --bodies entry of the wrong shape, and a body file that is not UTF-8, are exit 2 with one line, not a traceback", sh.returncode == 2 and nu.returncode == 2 and "Traceback" not in sh.stderr + nu.stderr, (sh.returncode, sh.stderr, nu.returncode, nu.stderr))
        case("RI-MISSING a --bodies file that is not JSON is exit 2 with one line, not a traceback", bj.returncode == 2 and "is not JSON" in bj.stderr and "Traceback" not in bj.stderr, (bj.returncode, bj.stderr))
        case("RI-EMPTY a range with no commit (PREV and DEV swapped) is an error, not an empty list", empty is not None and "holds no commit" in empty, empty)
    found = check("Fix #1", "Closes #2", ["fine", "Resolves #3"])
    case("RI-CHECK a dirty PR is named by where: title, body, commit 2", [f.split(":")[0] for f in found] == ["title", "body", "commit 2"], found)
    case("RI-CHECK a clean PR finds nothing", check("A title", "Addresses at release: #4", ["a message"]) == [])
    with tempfile.TemporaryDirectory(prefix="release-issues-cli-") as d:
        me = [sys.executable, "-I", str(Path(__file__).resolve())]
        Path(d, "clean.txt").write_text("Addresses at release: #4\n"); Path(d, "dirty.txt").write_text("It closes #4.\n"); Path(d, "c.txt").write_text("fine\n----\nResolves #3\n")
        ok = subprocess.run([*me, "check", "--title", "T", "--body-file", str(Path(d, "clean.txt"))], capture_output=True, text=True)
        bad = subprocess.run([*me, "check", "--title", "T", "--body-file", str(Path(d, "dirty.txt")), "--commits-file", str(Path(d, "c.txt"))], capture_output=True, text=True)
        tr = subprocess.run([*me, "trailer", "--body-file", str(Path(d, "clean.txt"))], capture_output=True, text=True)
        none = subprocess.run([*me, "check", "--body-file", str(Path(d, "no-such-file.txt"))], capture_output=True, text=True)
        case("RI-CHECK from the command line: exit 0 and no output for a clean PR", ok.returncode == 0 and ok.stdout == "", (ok.returncode, ok.stdout))
        case("RI-CHECK from the command line: exit 1 and one line each for the body and commit 2 of a dirty PR", bad.returncode == 1 and [l.split(":")[0] for l in bad.stdout.splitlines()] == ["body", "commit 2"], (bad.returncode, bad.stdout))
        case("RI-TRAILER from the command line: the issue, one per line", tr.returncode == 0 and tr.stdout == "#4\n", (tr.returncode, tr.stdout))
        case("RI-CHECK a file that cannot be read is exit 2 with one line, not a pass", none.returncode == 2 and none.stdout == "" and "cannot read" in none.stderr, (none.returncode, none.stderr))
    mid = lambda body: [f for f in check("T", body, []) if "not at the start of a line" in f]
    case("RI-MIDLINE a trailer written mid-line after other text is reported, the line is quoted and the author is told to put it on its own line",
         len(mid("Part of #5214. Addresses at release: #5214.")) == 1 and "line: Part of #5214. Addresses at release: #5214." in mid("Part of #5214. Addresses at release: #5214.")[0]
         and "put it on its own line" in mid("Part of #5214. Addresses at release: #5214.")[0] and mid("Part of #5214. Addresses at release: #5214.")[0].startswith("body: "), check("T", "Part of #5214. Addresses at release: #5214.", []))
    case("RI-MIDLINE a trailer on its own line is not reported: no indent, spaces, a tab, other lines around it", all(check("T", b, []) == [] for b in ("Addresses at release: #5", "   Addresses at release: #5", "\tAddresses at release: #5", "Part of #5.\n\nAddresses at release: #5\nmore text\n")), [check("T", b, []) for b in ("Addresses at release: #5", "   Addresses at release: #5", "\tAddresses at release: #5")])
    case("RI-MIDLINE the phrase inside an inline code span, a backtick fence or a tilde fence is not reported", all(check("T", b, []) == [] for b in ("write `see Addresses at release: #5` like this", "```\nsee Addresses at release: #5\n```\n", "~~~\nsee Addresses at release: #5\n~~~\n")), [check("T", b, []) for b in ("write `see Addresses at release: #5` like this", "```\nsee Addresses at release: #5\n```\n", "~~~\nsee Addresses at release: #5\n~~~\n")])
    case("RI-MIDLINE `Addresses at release: none` mid-line is not reported (no issue follows), and neither is the phrase with no reference", check("T", "Part of #5. Addresses at release: none", []) == [] and check("T", "so Addresses at release: soon", []) == [])
    case("RI-MIDLINE a list marker or a quote marker before the phrase defeats the anchor, so `- Addresses at release: #5` and `> Addresses at release: #5` are reported", len(mid("- Addresses at release: #5")) == 1 and len(mid("> Addresses at release: #5")) == 1 and len(mid("* a\n  - Addresses at release: o/r#5")) == 1, [mid("- Addresses at release: #5"), mid("> Addresses at release: #5")])
    case("RI-MIDLINE a CRLF body: the phrase mid-line is reported, the trailer on its own line is not", len(mid("Part of #5. Addresses at release: #5\r\nmore\r\n")) == 1 and "\r" not in mid("Part of #5. Addresses at release: #5\r\nmore\r\n")[0] and check("T", "text\r\n\r\nAddresses at release: #5\r\n", []) == [], check("T", "text\r\n\r\nAddresses at release: #5\r\n", []))
    case("RI-MIDLINE two offending lines give two findings, one each", len(mid("a Addresses at release: #1\nb\n- Addresses at release: #2")) == 2, mid("a Addresses at release: #1\nb\n- Addresses at release: #2"))
    case("RI-MIDLINE the match is case-insensitive, like the trailer's own", len(mid("x ADDRESSES AT RELEASE: #5")) == 1, mid("x ADDRESSES AT RELEASE: #5"))
    case("RI-MIDLINE a long offending line is quoted truncated, not in full", len(mid("x " * 200 + "Addresses at release: #5")) == 1 and len(mid("x " * 200 + "Addresses at release: #5")[0]) < 400, [len(f) for f in mid("x " * 200 + "Addresses at release: #5")])
    case("RI-MIDLINE a code span before the phrase does not make it a trailer: `x` Addresses at release: #5 and see `PR` Addresses at release: #5 are reported (the real parser sees a line that starts with a backtick or a word)", len(mid("`x` Addresses at release: #5")) == 1 and len(mid("see `PR` Addresses at release: #5")) == 1, (mid("`x` Addresses at release: #5"), mid("see `PR` Addresses at release: #5")))
    case("RI-MIDLINE a line that is only a code span holding the phrase is code, not reported", check("T", "`Addresses at release: #5`", []) == [], check("T", "`Addresses at release: #5`", []))
    case("RI-MIDLINE a multi-backtick span before the phrase is a span too: ``a ` b`` Addresses at release: #5 is reported", len(mid("``a ` b`` Addresses at release: #5")) == 1, mid("``a ` b`` Addresses at release: #5"))
    case("RI-MIDLINE a span AFTER a correct own-line trailer on the same line is not reported (the trailer is at the start of the line)", check("T", "Addresses at release: #5 and `code`", []) == [] and check("T", "Addresses at release: #5 see ``a ` b``\n", []) == [], check("T", "Addresses at release: #5 and `code`", []))
    case("RI-MIDLINE the span fill changes nothing else: without_code still puts a space where a span was", without_code("x`y`z").split() == ["x", "z"] and without_code("`x` a") == "  a", without_code("`x` a"))
    case("RI-MIDLINE the quoted line never holds the internal span marker: a removed span shows as `…`", len(mid("`x` Addresses at release: #5")) == 1 and "\x00" not in mid("`x` Addresses at release: #5")[0] and "line: `…` Addresses at release: #5)" in mid("`x` Addresses at release: #5")[0], mid("`x` Addresses at release: #5"))
    both = "Addresses at release: #1\nAlso Addresses at release: #2.\n"
    case("RI-MIDLINE a body with a correct own-line trailer for #1 and a mid-line one for #2 is reported for the mid-line one, while the trailer parser still names only #1", trailer_issues(both) == ["#1"] and len(mid(both)) == 1 and "Also Addresses" in mid(both)[0], (trailer_issues(both), mid(both)))
    case("RI-MIDLINE only the body is scanned: a title or a commit message carrying the phrase mid-line is not reported by this rule", check("Part of #5. Addresses at release: #5", "", ["Part of #5. Addresses at release: #5"]) == [])
    case("RI-MIDLINE a clean PR (own-line trailer, ordinary prose) still finds nothing", check("A title", "Part of the work.\n\nAddresses at release: #4, o/r#9\n", ["a message"]) == [])
    with tempfile.TemporaryDirectory(prefix="release-issues-mid-") as d:
        me = [sys.executable, "-I", str(Path(__file__).resolve())]
        Path(d, "mid.txt").write_text("Part of #5214. Addresses at release: #5214.\n"); Path(d, "own.txt").write_text("Part of #5214.\n\nAddresses at release: #5214.\n")
        bad = subprocess.run([*me, "check", "--body-file", str(Path(d, "mid.txt"))], capture_output=True, text=True)
        ok = subprocess.run([*me, "check", "--body-file", str(Path(d, "own.txt"))], capture_output=True, text=True)
        case("RI-MIDLINE from the command line: a mid-line body prints the finding on stdout and exits 1; an own-line body exits 0 with no output", bad.returncode == 1 and bad.stdout.startswith("body: ") and "Addresses at release: #5214." in bad.stdout and ok.returncode == 0 and ok.stdout == "", (bad.returncode, bad.stdout, ok.returncode, ok.stdout))
    here = Path(__file__).resolve().parent.parent / ".github" / "workflows"
    # The cells below name only what every repository that copies this file has: fixed-in-dev.yml (itself copied unchanged), and whichever
    # workflow runs `release_issues.py check` (each repository writes its own; here pr-checks.yml, in engram a step of its own pr-checks.yml).
    allwf = sorted(list(here.glob("*.yml")) + list(here.glob("*.yaml"))) if here.is_dir() else []
    checkers = [(w, t) for w in allwf for t in [w.read_text(encoding="utf-8")] if "release_issues.py check" in t]
    for text, want in [("on:\n  pull_request:\n    types: [opened]\n  merge_group:\n", ""), ("on:\n  pull_request:\n    branches: [dev]\n", "    branches: [dev]"), ("on:\n  push:\n", None),
                       ("on:\n  pull_request:\n    types: [opened]\n    branches: [main]\njobs:\n", "    branches: [main]"), ("on:\n  merge_group:\n  pull_request:\n    branches: [dev, main]\n", "    branches: [dev, main]")]:
        case("RI-WORKFLOWS the pull_request trigger's branches filter is read as %r from %r" % (want, text[:40]), pr_branches(text) == want, pr_branches(text))
    case("RI-WORKFLOWS a branches filter on ANOTHER trigger after pull_request is not read as pull_request's", pr_branches("on:\n  pull_request:\n    types: [x]\n  push:\n    branches: [dev]\n") == "")
    case("RI-WORKFLOWS no pull_request trigger, or a filter without dev, does not cover dev; no filter, or one with dev, does", [branches_ok(x) for x in (None, "    branches: [main]", "", "    branches: [dev]", "    branches: [dev, main]")] == [False, False, True, True, True])
    case("RI-WORKFLOWS some workflow runs `release_issues.py check` for pull requests, with no branches filter or one that holds dev, and names this script",
         bool(checkers) and all(branches_ok(pr_branches(t)) and "tools/release_issues.py" in t and (here.parent.parent / "tools" / "release_issues.py").is_file()
                                for w, t in checkers), [(w.name, pr_branches(t)) for w, t in checkers])
    unseen = [w.name for w, t in checkers if not run_blocks_with(t, "release_issues.py check")]
    case("RI-WORKFLOWS the call `release_issues.py check` sits inside a run: value the scan can read (else the cell below would pass without looking)", bool(checkers) and not unseen, unseen)
    shell_bad = [x for w, t in checkers for x in shell_bad_lines(t, "release_issues.py check")]
    case("RI-WORKFLOWS the whole run: block that runs `release_issues.py check` holds no ${{ }} expression (before or after the call)", bool(checkers) and not shell_bad, shell_bad)
    case("RI-WORKFLOWS the workflow that runs `release_issues.py check` has no pull_request_target trigger (it would run with the base's secrets on a fork's text)", bool(checkers) and all(not has_trigger(t, "pull_request_target") for w, t in checkers), [w.name for w, t in checkers])
    blocks = run_blocks_with("jobs:\n  j:\n    steps:\n      - run: |\n          a ${{ x }}\n          python3 tools/release_issues.py check\n          b ${{ y }}\n      - run: |\n          c\n", "release_issues.py check")
    sample = "jobs:\n  j:\n    steps:\n      - run: |\n          a ${{ x }}\n          python3 tools/release_issues.py check\n          b ${{ y }}\n      - run: |\n          c ${{ z }}\n"
    case("RI-WORKFLOWS shell_bad_lines reports a ${{ }} before AND after the call, and none from another block", [x.strip() for x in shell_bad_lines(sample, "release_issues.py check")] == ["a ${{ x }}", "b ${{ y }}"], shell_bad_lines(sample, "release_issues.py check"))
    case("RI-WORKFLOWS has_trigger sees pull_request_target and not a word that merely contains it", has_trigger("on:\n  pull_request_target:\n", "pull_request_target") and not has_trigger("on:\n  pull_request:\n", "pull_request_target") and not has_trigger("x: pull_request_target:", "pull_request_target"))
    for name, wf in [("a single-line run:", "steps:\n  - run: python3 tools/release_issues.py check --title \"${{ github.event.pull_request.title }}\"\n"),
                     ("a double-quoted run:", "steps:\n  - run: \"python3 tools/release_issues.py check ${{ x }}\"\n"),
                     ("a run: | with a comment after the bar", "steps:\n  - run: | # go\n      python3 tools/release_issues.py check ${{ x }}\n"),
                     ("a run: |2 block", "steps:\n  - run: |2\n      python3 tools/release_issues.py check ${{ x }}\n"),
                     ("a plain multi-line run:", "steps:\n  - run: python3 tools/release_issues.py check\n      ${{ x }}\n")]:
        case("RI-WORKFLOWS shell_bad_lines sees a ${{ }} in %s" % name, len(shell_bad_lines(wf, "release_issues.py check")) == 1, shell_bad_lines(wf, "release_issues.py check"))
    case("RI-WORKFLOWS a call in a comment or a name, not in a run: value, is found in no block (the real-file cell refuses that)", run_blocks_with("steps:\n  # python3 tools/release_issues.py check\n  - name: release_issues.py check\n    run: echo hi\n", "release_issues.py check") == [])
    case("RI-WORKFLOWS a run: block ends at its sibling key, wide dash or narrow: an env: expression after it is not a shell line",
         shell_bad_lines("steps:\n  - run: |\n      python3 tools/release_issues.py check\n    env:\n      A: ${{ y }}\n", "release_issues.py check") == [] and shell_bad_lines("steps:\n  -   run: |\n        python3 tools/release_issues.py check\n      env:\n        A: ${{ y }}\n", "release_issues.py check") == [])
    for text, ok in [("on:\n  pull_request:\n    branches-ignore: [dev]\n", False), ("on:\n  pull_request:\n    branches:\n      - dev\n      - main\n", True), ("on:\n  pull_request:\n    branches: [dev-x]\n", False),
                     ("on:\n  pull_request:\n    branches: ['!dev']\n", False), ("on:\n  pull_request:\n    paths: ['src/**']\n", False), ("on: pull_request\n", True), ("on: [push]\n", False),
                     ("on:\n  pull_request:\n    types: [opened]\n", True), ("on:\n  pull_request:\n    branches: [main]\n", False)]:
        case("RI-WORKFLOWS branches_ok(pr_branches(%r)) is %s" % (text, ok), branches_ok(pr_branches(text)) is ok, pr_branches(text))
    for text, want in [("on: [pull_request_target]\n", True), ("on: pull_request_target\n", True), ("on:\n  - pull_request_target\n", True), ("on:\n  pull_request_target:\n", True), ("on:\n  pull_request:\n", False)]:
        case("RI-WORKFLOWS has_trigger(%r, pull_request_target) is %s" % (text, want), has_trigger(text, "pull_request_target") is want)
    for text, ok in [("on:\n  pull_request:\n    branches: [main] # not dev\n", False), ("on:\n  pull_request:\n    branches:\n      - main\n      # - dev\n", False), ("on:\n  pull_request:\n    branches: ['dev/**']\n", False),
                     ("on:\n  pull_request: {branches: [dev]}\n", False), ("on: {pull_request: {branches: [main]}}\n", False), ("on: push # pull_request\n", False),
                     ("on:\n  - pull_request\n", True), ("on:\n  'pull_request':\n    types: [opened]\n", True), ("on:\n  pull_request:\n    branches: [dev] # the line\n", True)]:
        case("RI-WORKFLOWS (round 2) branches_ok(pr_branches(%r)) is %s" % (text, ok), branches_ok(pr_branches(text)) is ok, pr_branches(text))
    for text, want in [("on:\n  'pull_request_target':\n", True), ('on:\n  "pull_request_target":\n', True), ("on:\n  - 'pull_request_target'\n", True), ("on:\n  - pull_request_target # c\n", True), ("'on': pull_request_target\n", True), ("on: push # pull_request_target\n", False)]:
        case("RI-WORKFLOWS (round 2) has_trigger(%r, pull_request_target) is %s" % (text, want), has_trigger(text, "pull_request_target") is want)
    case("RI-CODE a CRLF body: a stray backtick still cannot hide a keyword in a later paragraph", len(check("", "a ` b\r\n\r\nfixes #1\r\n\r\nc ` d", [])) == 1)
    case("RI-TRAILER a CRLF fence and an indented fence (0-3 spaces) are examples; the real trailer after them is read", trailer_issues("```\r\nAddresses at release: #99\r\n```\r\nAddresses at release: #5") == ["#5"] and trailer_issues("  ```\n  Addresses at release: #99\n  ```\nAddresses at release: #5") == ["#5"],
         (trailer_issues("```\r\nAddresses at release: #99\r\n```\r\nAddresses at release: #5"), trailer_issues("  ```\n  Addresses at release: #99\n  ```\nAddresses at release: #5")))
    case("RI-CODE a backtick line whose info string holds a backtick is not a fence opener: a keyword after it is not hidden", len(check("", "```a`b\n\nfixes #1\n\n```", [])) == 1, check("", "```a`b\n\nfixes #1\n\n```", []))
    case("RI-CODE a fence closed by a LONGER run (CommonMark) is closed there: a keyword after it is not hidden; the content inside still is", [w for w in without_code("```\ncode Fixes #1\n````\nfixes #2\n").split()] == ["fixes", "#2"], without_code("```\ncode Fixes #1\n````\nfixes #2\n"))
    case("RI-CODE a tilde line does not close a backtick fence, nor the other way round", without_code("```\nFixes #1\n~~~\nFixes #2\n```\nfixes #3\n").split() == ["fixes", "#3"] and without_code("~~~\nFixes #1\n```\nFixes #2\n~~~\nfixes #3\n").split() == ["fixes", "#3"], without_code("```\nFixes #1\n~~~\nFixes #2\n```\nfixes #3\n"))
    case("RI-CODE a SHORTER run does not close a fence (the opener stays open to the next closer that is long enough)", without_code("````\nFixes #1\n```\nFixes #2\n````\nfixes #3\n").split() == ["fixes", "#3"], without_code("````\nFixes #1\n```\nFixes #2\n````\nfixes #3\n"))
    case("RI-CODE fence stripping stays linear with long openers and short closers: 8,000 openers of 20 backticks and 8,000 closers of 3, under a second", (lambda t0: (without_code(("`" * 20 + "\n```\n") * 8000), __import__("time").time() - t0)[1] < 1.0)(__import__("time").time()))
    case("RI-CODE a fence closed by an indented closer: a keyword after it, before a later fence, is not hidden", len(check("", "```\ncode\n   ```\nfixes #1\n\n```\nsecond\n```", [])) == 1, check("", "```\ncode\n   ```\nfixes #1\n\n```\nsecond\n```", []))
    case("RI-CODE a stray backtick cannot hide a keyword in a LATER paragraph (a span never crosses a blank line)", len(check("", "the ` char is odd\n\nFixes #4\n\nrun `make` now", [])) == 1, check("", "the ` char is odd\n\nFixes #4\n\nrun `make` now", []))
    case("RI-CODE a span is replaced by a space, so the words around it stay apart", without_code("x`y`z").split() == ["x", "z"], without_code("x`y`z"))
    t0 = __import__("time").time(); without_code("```x\n" * 13000); without_code("~~~ w\n" * 13000); slow = __import__("time").time() - t0
    case("RI-CODE fence stripping is linear too: 13,000 fence-opener lines with no closer take under a second", slow < 1.0, slow)
    case("RI-CODE fences: a closed fence is cut with its content; an unclosed opener is not a fence", without_code("a\n```\nFixes #1\n```\nb\n~~~\nFixes #2\n").split() == ["a", "b", "~~~", "Fixes", "#2"], without_code("a\n```\nFixes #1\n```\nb\n~~~\nFixes #2\n"))
    case("RI-WORKFLOWS run_blocks_with returns the whole block that holds the call and no other", len(blocks) == 1 and [x.strip() for x in blocks[0]] == ["a ${{ x }}", "python3 tools/release_issues.py check", "b ${{ y }}"], blocks)
    wf1 = here / "fixed-in-dev.yml"
    text = wf1.read_text(encoding="utf-8") if wf1.is_file() else ""
    case("RI-WORKFLOWS fixed-in-dev.yml exists, runs for pull requests into dev only, and names an existing script",
         bool(text) and re.search(r"pull_request:\s*\n(?:.*\n)*?\s+branches:\s*\[dev\]", text) is not None and "tools/release_issues.py" in text and (here.parent.parent / "tools" / "release_issues.py").is_file(), "fixed-in-dev.yml")
    bad = [l for l in text.splitlines() if "${{" in l and not re.match(r"\s+[A-Za-z_-]+:\s*\"?[\w-]*\$\{\{[^}]*\}\}\"?\s*$", l)]
    case("RI-WORKFLOWS fixed-in-dev.yml puts a ${{ }} expression only as the whole value of a YAML key, never into a shell line", bool(text) and not bad, bad)
    case("RI-WORKFLOWS fixed-in-dev.yml checks out the tip of dev (base.ref), never the pull request's own commit, so it runs none of its code", re.search(r"^\s+ref:\s*\$\{\{\s*github\.event\.pull_request\.base\.ref\s*\}\}\s*$", text, re.MULTILINE) is not None, "fixed-in-dev.yml")
    case("RI-WORKFLOWS fixed-in-dev.yml acts only on a merged pull request, not on one closed without merging", "github.event.pull_request.merged == true" in text, "fixed-in-dev.yml")
    case("RI-WORKFLOWS fixed-in-dev.yml has no trigger but pull_request", bool(text) and re.search(r"^\s*(push|pull_request_target|workflow_dispatch|schedule|issue_comment):", text, re.MULTILINE) is None, "fixed-in-dev.yml")
    # RI-LABEL: the label step of fixed-in-dev.yml, its `run:` block executed with a stub `gh` that only records its calls
    wf = here / "fixed-in-dev.yml"
    block = ""
    if wf.is_file():
        lines = wf.read_text(encoding="utf-8").split("\n")
        i = next((n for n, l in enumerate(lines) if l.strip() == "run: |"), None)
        if i is not None:
            ind = len(lines[i + 1]) - len(lines[i + 1].lstrip())
            block = "\n".join(l[ind:] for l in lines[i + 1:] if l.startswith(" " * ind) or not l.strip()) + "\n"
    root = Path(__file__).resolve().parent.parent
    with tempfile.TemporaryDirectory(prefix="release-issues-label-") as d:
        Path(d, "bin").mkdir(); Path(d, "tmp").mkdir()
        Path(d, "bin", "gh").write_text('#!/bin/bash\necho "$*" >> "$GH_LOG"\n[ "$1 $2 $3" = "issue edit ${FAIL_ON:-none}" ] && exit 1\nexit 0\n'); os.chmod(Path(d, "bin", "gh"), 0o755)
        Path(d, "block.sh").write_text(block)

        def label(body, fail_on="", repo="org/repo"):
            log = Path(d, "log"); log.write_text("")
            p = subprocess.run(["bash", "-e", str(Path(d, "block.sh"))], cwd=root, capture_output=True, text=True,
                               env={**os.environ, "PATH": str(Path(d, "bin")) + os.pathsep + os.environ["PATH"], "GH_LOG": str(log), "RUNNER_TEMP": str(Path(d, "tmp")), "REPO": repo, "PR_BODY": body, "FAIL_ON": fail_on})
            edits = [l.split()[2] for l in log.read_text().splitlines() if l.startswith("issue edit")]
            label.log = log.read_text()
            return p.returncode, edits, p.stdout
        rc, edits, out = label("x\nAddresses at release: #5, other/x#6, Org/Repo#7\n")
        case("RI-LABEL the label step labels #5 and Org/Repo#7 (any letter case of the repository) and leaves another repository's issue, with a notice", bool(block) and rc == 0 and edits == ["5", "7"] and "other/x#6" in out, (rc, edits, out))
        case("RI-LABEL the label is created with --force (else every merge after the first stops at `label create`)", re.search(r"^label create fixed-in-dev .*--force", label.log, re.MULTILINE) is not None, label.log)
        rc, edits, out = label("Addresses at release: #5\n", repo="Org/Repo")
        case("RI-LABEL a repository written with capitals on the runner still matches a trailer in lower case", rc == 0 and edits == ["5"], (rc, edits, out))
        rc, edits, out = label("Addresses at release: #5 #8\n", "5")
        case("RI-LABEL one issue that cannot be labelled turns the step red and the others are still tried", rc == 1 and edits == ["5", "8"], (rc, edits))
        rc, edits, out = label("")
        case("RI-LABEL a body with no trailer labels nothing and passes", rc == 0 and edits == [], (rc, edits))
        rc, edits, out = label("```\nAddresses at release: #5\n```\n")
        case("RI-LABEL a trailer inside a fenced example labels nothing", rc == 0 and edits == [], (rc, edits))
    print("release_issues.py: %d failed" % len(failed) if failed else "release_issues.py: all cases passed")
    return 4 if failed else 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
