#!/usr/bin/env python3
"""host_fact_advise.py — advisory scanner for host facts in PR text (engram issue 5134, item 2).

A host fact is a detail of one machine that has no business in published text:
a home-directory path with a real account name in it, an ACL entry naming a
real account, a numeric gid. This tool reports WHERE such a thing appears and
which family it belongs to. It never prints the text it found, and it never
prints an absolute path: it exists to keep those out of published text.

Usage:
    python3 tools/host_fact_advise.py [--text LABEL=PATH]... [--diff-file PATH]

    --text      scan the file PATH as plain text; LABEL names it in the output
                (one token matching [A-Za-z0-9:_.-]+, e.g. title, body,
                commit:abc1234). Repeatable.
    --diff-file scan a unified diff; ONLY added lines are scanned, and the line
                number reported is the one in the new file.

Output, one line per hit: ``<label>:<lineno> <family>``, deduplicated per
(label, line, family). Families: acl-long, acl-short, home-mac, home-linux, gid.

Exit codes:
    0 — the scan ran (hits or not: this tool advises, it never blocks)
    2 — bad arguments or an unreadable input file (never 0 on those)

Diff mode skips three files by WHOLE path (they carry these shapes on purpose):
this tool, its test file, and the pr-checks workflow. A file with the same base
name in another directory is scanned.

``scan_text(label, text)`` is the pure function the CLI wraps; import it to run
the rules over any other corpus. Stdlib only. This module reads only the files
named on its command line.
"""

import argparse
import re
import sys

FAMILIES = ("acl-long", "acl-short", "home-mac", "home-linux", "gid")

# The home-path arms are assembled from parts so this file does not itself carry
# a complete home path as one literal (the repo's leak scrubs read those as host
# facts). The two arms are PLAIN SUBSTRING matches: no ``^`` and no leading
# boundary, on purpose. A path written relative with ``..`` climbing out still
# contains the absolute form, so anchoring either arm would silently retire it.
_MAC = "/" + "Us" + "ers" + "/"
_LINUX = "/" + "ho" + "me" + "/"
_NAME = r"([A-Za-z0-9._-]+)"

_RULES = (
    ("acl-long", re.compile(r"(?:default:)?(?:user|group):" + _NAME + r":[rwx-]{2,3}")),
    ("acl-short", re.compile(r"(?<![A-Za-z0-9])(?:d:)?[ug]:" + _NAME + r":[rwxX-]{1,4}")),
    ("home-mac", re.compile(re.escape(_MAC) + _NAME + "/")),
    ("home-linux", re.compile(re.escape(_LINUX) + _NAME + "/")),
    # Three alternatives, each separator spelling allowing whitespace after it.
    # Prose like "the group 1000 members" is an accepted false positive: this
    # step advises and a reader decides.
    ("gid", re.compile(
        r"\bgid[=:]?\s*\d{2,6}\b"
        r"|\bgroup(?:[:=]\s*|\s+)\d{2,6}\b"
        r"|\bgroups=\d"
    )),
)

_PLACEHOLDERS = frozenset(
    "seat user me you example runner shared x alice bob carol dave someone "
    "nobody root daemon wheel staff admin everyone your_user".split()
)
_WORKTREE_ID = re.compile(r"agent-[0-9a-f]{8,}")

SELF_PATHS = frozenset({
    "tools/host_fact_advise.py",
    "tests/test_host_fact_advise.py",
    ".github/workflows/pr-checks.yml",
})

OUTSIDE = "<outside-repo>"
_LABEL_OK = re.compile(r"[A-Za-z0-9:_.-]+")
_HUNK = re.compile(r"^@@ -\d+(?:,(\d+))? \+(\d+)(?:,(\d+))? @@")


def _lines(text):
    """Split on newlines only (``str.splitlines`` also splits on form feed, NEL, U+2028 and a lone
    carriage return, which would shift the line numbers this tool reports and the hunk counts it
    follows). One trailing carriage return per line is dropped, so CRLF text reads as LF."""
    parts = text.split("\n")
    if parts and parts[-1] == "":
        parts.pop()
    return [x[:-1] if x.endswith("\r") else x for x in parts]


def _is_placeholder(capture):
    c = capture.casefold()
    return (
        c in _PLACEHOLDERS
        or c.startswith("placeholder_")
        or c.isdigit()
        or _WORKTREE_ID.fullmatch(c) is not None
    )


def _line_families(line):
    found = []
    for family, rx in _RULES:
        pos = 0
        while True:
            # search from just past the previous match START (not its end), so a
            # quiet placeholder match cannot swallow the separator a real one
            # starts on
            m = rx.search(line, pos)
            if m is None:
                break
            capture = m.group(1) if rx.groups else None
            if capture is None or not _is_placeholder(capture):
                found.append(family)
                break
            pos = m.start() + 1
    return found


def scan_text(label, text):
    """Return ``[(label, lineno, family), ...]``, one per (line, family), in line order."""
    hits = []
    for lineno, line in enumerate(_lines(text), start=1):
        for family in _line_families(line):
            hits.append((label, lineno, family))
    return hits


def _diff_label(path):
    if path.startswith("/") or ".." in path:
        return OUTSIDE
    return path


def scan_diff(text):
    """Scan the ADDED lines of a unified diff; line numbers are new-file ones."""
    hits = []
    seen = set()
    lines = _lines(text)
    i = 0
    path = None
    while i < len(lines):
        line = lines[i]
        if line.startswith("+++ "):
            raw = line[4:].split("\t")[0]
            if raw == "/dev/null":
                path = None
            else:
                path = raw[2:] if raw.startswith("b/") else raw
            i += 1
            continue
        m = _HUNK.match(line)
        if m is None:
            i += 1
            continue
        old_left = int(m.group(1)) if m.group(1) is not None else 1
        new_no = int(m.group(2))
        new_left = int(m.group(3)) if m.group(3) is not None else 1
        i += 1
        # the hunk's own counts decide where it ends, so an added line whose
        # text starts with ``++ `` is not mistaken for a file header
        while i < len(lines) and (old_left > 0 or new_left > 0):
            body = lines[i]
            tag = body[:1]
            if tag == "\\":
                i += 1
                continue
            if tag == "+":
                new_left -= 1
                if path is not None and path not in SELF_PATHS:
                    for family in _line_families(body[1:]):
                        key = (_diff_label(path), new_no, family)
                        if key not in seen:
                            seen.add(key)
                            hits.append(key)
                new_no += 1
            elif tag == "-":
                old_left -= 1
            else:
                old_left -= 1
                new_left -= 1
                new_no += 1
            i += 1
    return hits


class _Parser(argparse.ArgumentParser):
    def error(self, message):  # never echo argument values: they may be paths
        print("host_fact_advise: error — bad arguments (see --help)", file=sys.stderr)
        sys.exit(2)


def _read(path):
    try:
        with open(path, "rb") as fh:
            return fh.read().decode("utf-8", errors="replace")
    except OSError:
        return None


def main(argv=None):
    parser = _Parser(description="Advisory scan for host facts in PR text.")
    parser.add_argument("--text", action="append", default=[], metavar="LABEL=PATH")
    parser.add_argument("--diff-file", default=None, metavar="PATH")
    args = parser.parse_args(argv)
    if not args.text and args.diff_file is None:
        parser.error("no input")

    jobs = []
    for spec in args.text:
        label, sep, path = spec.partition("=")
        if not sep or not path or not _LABEL_OK.fullmatch(label):
            print("host_fact_advise: error — a --text label must be one token matching "
                  "[A-Za-z0-9:_.-]+ followed by =PATH", file=sys.stderr)
            return 2
        jobs.append((label, path))

    out = []
    for label, path in jobs:
        text = _read(path)
        if text is None:
            print(f"host_fact_advise: error — cannot read the input for --text label '{label}'",
                  file=sys.stderr)
            return 2
        out.extend(scan_text(label, text))
    if args.diff_file is not None:
        text = _read(args.diff_file)
        if text is None:
            print("host_fact_advise: error — cannot read the --diff-file input", file=sys.stderr)
            return 2
        out.extend(scan_diff(text))

    seen = set()
    for label, lineno, family in out:
        key = (label, lineno, family)
        if key in seen:
            continue
        seen.add(key)
        print(f"{label}:{lineno} {family}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
