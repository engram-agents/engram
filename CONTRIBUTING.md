# Contributing to ENGRAM

Thank you for helping. This page is short on purpose.

## Branches

- Open pull requests against `dev`.
- `main` holds releases. It is GitHub's default branch, so a plain clone lands
  on a tagged release. Do not open routine pull requests against it.

## Before you start

- For anything large, open an issue first and say what you plan to change.
- Small fixes and doc corrections can go straight to a pull request.
- Run the tests that touch your change and say what you ran in the pull request.

## A new internal state file

Before you add a file that ENGRAM writes under its data directory, answer one
question: is this for the whole seat, or for one mind? A seat value is one that
every session and helper of the agent should see. A mind value describes one
context window. Then add one entry to `src/engram/engram_state_list.py` and
regenerate `docs/ENGRAM_STATE.md`
(`python3 src/engram/engram_state.py --readme > docs/ENGRAM_STATE.md`).
`tests/test_state_guard_5368.py` catches a file that Python code under `src/engram`
joins onto the data directory in the usual ways. It misses others, for example a
file named in a shell script, a skill or a TypeScript mod, a directory held in an
attribute or passed in from another file under a name of its own, or a new name
that fits the pattern of an existing entry. Its docstring says what it reads. A
green run does not answer the question for you.

## Pull requests from a fork

- A fork pull request gets a red check named
  `name-leak-gate (NOT SCANNED - fork PR)`. This is expected. Fork pull requests
  never receive the secret that check needs, so it cannot run.
  This check is not a required status check (the `dev` ruleset requires only
  `pr-checks`), so on its own it does not block a merge.
- It does not mean your change is wrong. A maintainer reads your branch's
  workflow and code changes, then re-pushes it as a branch in this repository
  so the check can run.
- Workflow runs on pull requests from forks may wait for a maintainer to
  approve them before they start.
- Why this is done, and how: `docs/internal/name-leak-gate-trusted-run.md`.

## Review and merge

- A pull request needs one approval and a passing `pr-checks`.
- A maintainer merges it. Squash merges use the pull request title.
- Issues close when the fix is released. If your pull request finishes an
  issue, put the line `Addresses at release: #N` in its description and use no
  closing word (`closes`, `fixes`, `resolves`) before an issue number, in the
  description, the title or a commit message. The issue is labelled
  `fixed-in-dev` at the merge and closed by the next release.
