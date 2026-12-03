#!/usr/bin/env python3
"""CODEOWNERS coverage check for the repository scripts the workflows run (engram-agents/engram#5000).

PHASE 1 STUB. This file fixes the public names and states the contract; it implements nothing. Every function below either raises
NotImplementedError or returns an empty/sentinel result that the contract makes the wrong answer, so the contract cells in
tests/test_codeowners_coverage_5000.py fail by assertion, never by ImportError. Phase 2 replaces the bodies and keeps the names.

Why it exists. `.github/CODEOWNERS` owns `/.github/` and one doc. The repo scripts the workflows execute are not owned, so a gate can be
weakened by editing the tool it runs, with no owner review. This check extracts every repo path the workflows' `run:` blocks invoke and
resolves each one against CODEOWNERS the way GitHub does. A referenced path nobody owns is reported, with the exact CODEOWNERS line to add
(one line per referenced path; there is no broad rule). Default-deny: a path is uncovered unless a rule owns it or EXCLUSIONS names it with
a reason.

Pattern semantics (the subset the cells test; NOT full CODEOWNERS fidelity):

  * a leading `/` anchors the pattern at the repository root; with no leading `/` it matches at any depth;
  * a trailing `/` matches the directory and everything under it;
  * `*` matches within one path segment, `**` matches across segments;
  * the LAST matching line wins (GitHub's rule), and a matching line with NO owners leaves the path unowned: it shadows an earlier match.

Exit codes of main(): 0 every referenced path is covered, no exclusion is stale, and the directory invocations equal DIRECTORY_INVOCATIONS; 1 any uncovered path, stale exclusion, unlisted or stale directory invocation (each is printed
with `<workflow>:<line>` and the CODEOWNERS line to add); 2 unreadable input or an empty extraction (the message names the file).
"""

from __future__ import annotations

from dataclasses import dataclass, field

# path -> one-line reason. Starts EMPTY: an entry is a deliberate, reasoned exception to default-deny. An entry that no workflow references
# any more is STALE and is reported (exit 1), so the list cannot rot.
EXCLUSIONS: dict[str, str] = {}

# directory -> one-line reason. Starts EMPTY, like EXCLUSIONS. The directory invocations that exist today (e.g. `pytest tests/ src/forum/tests/`)
# are not in the coverage domain (the design owner's ruling) but are default-deny as a category: a directory invocation not listed here is
# reported (exit 1), and a listed directory no workflow invokes any more is STALE and is reported (exit 1). Phase 2 fills in today's set.
DIRECTORY_INVOCATIONS: dict[str, str] = {}


class WorkflowParseError(Exception):
    """A workflow file could not be parsed. The message names the file."""


class EmptyExtractionError(Exception):
    """The workflows directory has `run:` blocks but not one repo path was extracted. A tool that finds nothing must not report all-covered."""


class CodeownersMissingError(Exception):
    """The CODEOWNERS file is absent. The message names the path."""


@dataclass
class Report:
    """What check() found.

    uncovered         one (path, workflow file name, line number, suggested CODEOWNERS line) per referenced path no rule owns and no
                      exclusion names. The suggested line is `/<path> @kepler-somnium @borges-funes` (the owners of the existing `/.github/`
                      rule). A path referenced from several places is listed once per place.
    stale_exclusions  EXCLUSIONS keys that no workflow references.
    directories       directory invocations (e.g. `pytest tests/ src/forum/tests/`), REPORTED only; not part of the coverage domain.
    """

    uncovered: list[tuple[str, str, int, str]] = field(default_factory=list)
    stale_exclusions: list[str] = field(default_factory=list)
    directories: dict[str, list[tuple[str, int]]] = field(default_factory=dict)


def extract_references(workflows_dir) -> dict[str, list[tuple[str, int]]]:
    """Repo-relative FILE path -> [(workflow file name, line number)] for every file a `run:` block invokes.

    The line number is the line of the workflow file on which the path appears. A leading `./` is not part of the key. Test files a workflow
    runs ARE in the domain. Paths in comments, `paths:` filters, `env:` values and echo strings are not invocations and are not extracted.
    Directories are not files: they come from extract_directory_invocations().

    Raises WorkflowParseError (the message names the file) when a workflow cannot be parsed, and EmptyExtractionError when the directory has
    `run:` blocks but no path was found.
    """
    return {}  # phase-1 stub: the wrong answer on any real workflow


def extract_directory_invocations(workflows_dir) -> dict[str, list[tuple[str, int]]]:
    """Directories a `run:` block invokes (e.g. `pytest tests/ src/forum/tests/`) -> [(workflow file name, line number)]. Reported only."""
    return {}  # phase-1 stub


def parse_codeowners(path) -> list[tuple[str, list[str]]]:
    """(pattern, owners) per rule, in file order; comments and blank lines are skipped. A rule with no owners has an empty owners list.

    Raises CodeownersMissingError (the message names the path) when the file is absent.
    """
    return []  # phase-1 stub


def owning_rule(path: str, rules: list[tuple[str, list[str]]]) -> tuple[str, list[str]] | None:
    """The LAST rule in `rules` whose pattern matches the repo-relative `path` (GitHub semantics), or None when no rule matches.

    A matching rule with no owners is still the answer (it un-owns the path); the caller reads its owners list.
    """
    raise NotImplementedError("phase 2")


def check(repo_root) -> Report:
    """Run the whole check on the repository at `repo_root` (its `.github/workflows/` and `.github/CODEOWNERS`) and return a Report."""
    return Report()  # phase-1 stub: reports nothing


def main(argv: list[str] | None = None) -> int:
    """CLI. `--repo-root PATH` names the repository (default: the repository this file is in). Returns the exit code (see the module docstring)."""
    return -1  # phase-1 stub: an exit code the contract never allows


if __name__ == "__main__":
    raise SystemExit(main())
