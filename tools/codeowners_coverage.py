#!/usr/bin/env python3
"""CODEOWNERS coverage check for the repository files the workflows run (engram-agents/engram#5000).

Why it exists. `.github/CODEOWNERS` owns `/.github/` and one doc. The repo files the workflows execute are not owned by that rule, so a gate
can be weakened by editing the tool or the test it runs, with no owner review. This check extracts every repo FILE the workflows' `run:`
blocks invoke and resolves each one against CODEOWNERS the way GitHub does. A referenced file nobody owns is reported, with the exact
CODEOWNERS line to add (one line per referenced file; there is no broad rule). Default-deny: a file is uncovered unless a rule owns it or
EXCLUSIONS names it with a reason.

What is in the domain, and what is not (the design owner's rulings on #5000).

  * IN: a repo file a `run:` block names where it is executed or handed to pytest: `python3 X`, `"$VENV/bin/python3" X`, `bash X`, `sh X`,
    `./X`, `X` run directly, `pytest X`, `python3 -m pytest X` (a `::node` suffix is dropped), a path after `&&` or on a later line of a
    multi-line block, `git show "$SHA:X"`, and a path that is the whole content of a quoted string in inline python (a heredoc, or
    `python3 -c "..."`). A file named under an invoked directory stays in the domain.
  * A DIRECTORY argument (an existing directory of the repo, or any argument written with a trailing slash) is its own category: reported with
    its workflow and line, not in the coverage domain, default-deny through DIRECTORY_INVOCATIONS (unlisted -> fail, listed but unused -> fail).
  * UNRESOLVED: a path-shaped argument under a watched root (WATCHED_ROOTS) that is neither an existing file nor a directory argument. It has
    its own heading and FAILS the check, so nothing the extractor could not classify is dropped silently.
  * SYMLINKS (round 4): CODEOWNERS matches the path that changes in a diff, and an edit to a symlink's real target does not touch the link's
    path (`tools/` holds symlinks into `src/engram/tools/`). So every file reference is resolved against the repo root, following a symlink
    anywhere in the path (a linked file or a linked parent directory). When the real file's path differs from the referenced one, BOTH are in
    the domain with the same workflow and line: the link (retargeting it changes what runs) and the real target. An uncovered target is
    printed `<target> (via <link>)` with its own suggested line; Report.symlinks maps link -> target. A link that leaves the repository root,
    points at nothing or loops is UNRESOLVED. One method does this (`_Collector._add_file`), so every invocation form goes through it.
  * OUT of the extraction, by ruling: files a gate reads but does not run, and files a listed script runs or imports (these are the gate
    inputs of #5007, handled apart; see below), paths in a second repo's checkout (`team-practice/...`), and scratch paths
    (`$RUNNER_TEMP/...`, `/tmp/...`, `${RUN_DIR}/...`: anything with a `$` or a leading `/`).

Known limits of the extractor (it reads shell text, it does not run it). The list below is what a planted control found NOT followed; a form
not on it is not thereby followed, and a file reached only through one of these is a silent miss (no finding, exit 0). It does not widen
extraction to "any path-shaped token on a run line": that would pull in echo strings and data greps, which the design owner's domain excludes.

  * a path built from a variable, or a command run in a directory set earlier (`cd tools && python3 x.py` reads `x.py` against the repo root);
  * `bash -c "..."` and `sh -c "..."` strings (the quoted command is not re-read);
  * `source X` and `. X`;
  * a `for f in a b; do python3 $f; done` loop (the path is in the list, the command uses the variable), and `xargs python3 X`;
  * `python3 -m coverage run X` (and any other `-m <tool> <path>` other than `pytest`): the path after a non-pytest module is not read;
  * a wrapper other than the few it skips (`env`, `time`, `sudo`, `exec`, `nohup`, `timeout N`): `timeout -k N S python3 X` and `uv run X` are
    not seen through;
  * an option whose value is a separate word and swallows the path (`bash -o pipefail X`: `pipefail` is read as the script);
  * a command wrapped in backticks;
  * a pytest flag whose value is an existing file or directory is read as a pytest argument (a false positive, not a miss).

Followed since round 2: `python -m a.b` when `a` is a watched root (`a/b.py`, else `a/b/__main__.py`; neither exists -> UNRESOLVED), and a
`$VAR` / `${VAR}` / `"$VAR"` first word followed by a path under a watched root. Since round 3 a `$VAR` interpreter's arguments are read as
python reads them: `-m a.b` as above, `-W` / `-X` with their value, other flags skipped.

Gate inputs (#5007, phase 2). A gate also depends on files it does not run: GATE_INPUTS declares them (path -> class, reason) and each must
exist (else STALE, exit 1) and be owned (else reported with the line to add, exit 1). Four drift rules find an UNDECLARED one, default-deny
(Report.undeclared_inputs: path -> [(rule, where)], exit 1); the failure text says a declaration means every later change needs a code-owner
approval, and that a contributor who thinks the cost is wrong for a file can argue for an exemption on issue #5007.

  * D1 test-run config: every conftest.py, pytest.ini, setup.cfg, tox.ini, pyproject.toml found by walking the repo tree (dot-directories
    skipped; the walk, not git, so a synthetic repo works).
  * D2 dependency specs: every existing file named after `-r`, `--requirement` or `--requirement=` in a workflow `run:` block.
  * D3 code loaded by path: a NON-TEST file the extraction references (not test_*.py, not conftest.py, not under tests/ or src/forum/tests/)
    that makes an AST call to spec_from_file_location, run_path or SourceFileLoader. Every `.py` string literal in it that resolves to a repo
    file (exactly, relative to the script's directory, or by a unique suffix among repo .py files; symlinks resolved) must be declared,
    exempted (GATE_INPUT_EXEMPTIONS: (script, literal) -> reason; a stale one exits 1), or already in the #5000 domain.
  * D4 test helpers: a non-test module under tests/ or src/forum/tests/ that a domain test file (an extracted test_*.py or conftest.py there)
    imports, followed through helper imports within those two directories. Product code outside them is out of scope by the ruling.

Known limits of the gate-input rules (a form not on this list is not thereby followed; a miss is silent, exit 0):

  * paths built at run time (a join, an f-string, an environment variable);
  * a `sys.path` root set at run time: D4 resolves imports against fixed roots only;
  * a computed `__import__` or `exec`, and importlib calls with a computed name;
  * pytest plugins loaded by entry point, and `-p` plugin names;
  * `.coveragerc` is declared, but no drift rule finds a NEW coverage config;
  * a `-c constraints` file (only `-r` is read), and a requirements file's own `-r` includes;
  * a load whose literal sits in a different file from the load call (the call in one module, the file name in another);
  * a literal that suffix-matches more than one repo file is not resolved, so not reported;
  * a test file that loads a helper by path is not covered by D3 (D3 skips test files; D4 sees imports only);
  * helpers imported only by non-domain tests are out of scope by design, and so are helpers imported only by a conftest.py no workflow names;
  * test files reached only through a directory invocation (`pytest tests/`) are not domain test files, so their helpers are not followed.

Pattern semantics (the subset the cells test; NOT full CODEOWNERS fidelity):

  * a leading `/` anchors the pattern at the repository root; with no leading `/` it matches at any depth;
  * a trailing `/` matches a DIRECTORY and everything under it, never a file of that name (gitignore: "If there is a separator at the end of
    the pattern then the pattern will only match directories"): `/tools/x/` owns `tools/x/a.py` and not a file `tools/x`;
  * `*` matches within one path segment and never crosses `/`; `?` matches exactly one character other than `/`; `**` as a whole segment
    matches across segments, as the last segment too (`/docs/**` owns `docs/a/b/c.md`). GitHub's own example: `docs/*` owns `docs/getting-started.md` and NOT `docs/build-app/troubleshooting.md`;
  * "and everything below" applies to a trailing `/` and to a last segment with no wildcard (`/tools` may name a directory); a last segment with
    `*` or `?` (`/tools/*`) owns one level only;
  * not supported, as on GitHub: backslash escapes, `!` negation, `[ ]` ranges;
  * the LAST matching line wins (GitHub's rule), and a matching line with NO owners leaves the path unowned: it shadows an earlier match.

Exit codes of main(): 0 every referenced file is covered, no exclusion is stale, the directory invocations equal DIRECTORY_INVOCATIONS and
nothing is unresolved; 1 any uncovered file, stale exclusion, unlisted or stale directory invocation, or unresolved path (each is printed with
`<workflow>:<line>`, and an uncovered file with the CODEOWNERS line to add); 2 unreadable input or an empty extraction (the message names the
file).

stdlib only: it runs in CI on python 3.12 without PyYAML, so the workflow text is read by hand, only as far as `run:` blocks need.
"""

from __future__ import annotations

import argparse
import ast
import os
import re
import sys
from dataclasses import dataclass, field
from pathlib import Path

# path -> one-line reason. Empty: an entry is a deliberate, reasoned exception to default-deny. An entry that no workflow references any more
# is STALE and is reported (exit 1), so the list cannot rot.
EXCLUSIONS: dict[str, str] = {}

# directory (no trailing slash) -> one-line reason. Directory invocations are not in the coverage domain (the design owner's ruling) but are
# default-deny as a category: a directory invocation not listed here is reported (exit 1), and a listed directory no workflow invokes any more
# is STALE and is reported (exit 1). A sub-directory invoked by name is its own entry; a directory used by several workflows is listed once.
DIRECTORY_INVOCATIONS: dict[str, str] = {
    "tests": "tests.yml's reference-collect step and nightly.yml's timing step run `pytest tests/ ...` over the whole suite; a whole-directory run by design",
    "src/forum/tests": "the forum service's own suite, collected together with `tests/` in the same two steps (tests.yml reference-collect, nightly.yml timing)",
    "tests/cascade_scenarios": "pr-checks.yml's cascade behaviour acceptance step runs every scenario module in this directory, so a new scenario is picked up without a workflow edit",
}

# Declared gate inputs (#5007): repo path -> (class, one-line reason). A gate input is a file a gate READS or LOADS but the workflows do not
# run, so the #5000 extraction cannot see it. Declaring one makes it owned (every later change needs a code-owner approval); the file must
# exist (else STALE, exit 1) and must be owned in CODEOWNERS (else reported with the line to add, exit 1). The drift rules D1 to D4 below find
# an undeclared one. Classes: loaded-by-path, test-run-config, dependency-spec, test-helper, baseline.
GATE_INPUTS: dict[str, tuple[str, str]] = {
    "src/build/engine/home_path_class.py": (
        "loaded-by-path",
        "scan-leaks.py loads it by file path for the home-path leak class, so an edit changes what the leak scan flags and no import search sees it",
    ),
    "src/engram/tools/policy_guard_list.py": (
        "loaded-by-path",
        "run_touched_tests.py loads it by file path to parse the merge policy's guard list, so an edit changes which guard tests are always selected",
    ),
    "pytest.ini": (
        "test-run-config",
        "pytest's own settings (markers, tmp-path retention, norecursedirs) apply to every gate that runs through pytest",
    ),
    "conftest.py": (
        "test-run-config",
        "the repo-root conftest: pytest loads it for every test root, and it puts the service-manager guard shims first on PATH",
    ),
    "tests/conftest.py": (
        "test-run-config",
        "shared fixtures and autouse guards for every test under tests/, including the module-isolation and sys.path checks",
    ),
    "src/forum/tests/conftest.py": (
        "test-run-config",
        "defaults for the forum suite, such as the stubbed GitHub baton lookup, applied to every forum test",
    ),
    ".coveragerc": (
        "test-run-config",
        "the coverage settings the nightly's test run measures with; its combine step reads this file to build the config it reports from",
    ),
    "requirements/requirements-dev.txt": (
        "dependency-spec",
        "the CI test jobs `pip install -r` it, so an edit changes the packages every gate's tests run against",
    ),
    "src/forum/requirements.txt": (
        "dependency-spec",
        "the CI test jobs `pip install -r` it for the forum suite, so an edit changes the packages those tests run against",
    ),
    "src/forum/tests/auth_plumbing.py": (
        "test-helper",
        "test-only plumbing the forum suite imports to attach auth tokens to its client, so an edit changes what those tests exercise",
    ),
    "tests/_hook_load_window.py": (
        "test-helper",
        "the window that restores sys.path and sys.modules around in-process hook loads, so an edit changes how the tests that import it isolate",
    ),
    "tests/_owner_store.py": (
        "test-helper",
        "stamps the schema version a hand-built store needs to pass the owner's start gate, so an edit changes what the owner tests accept",
    ),
    "tests/cascade_playbox.py": (
        "test-helper",
        "the cascade playbox harness: the cascade tests and acceptance scenarios build their state through it",
    ),
    "tests/data/truncating_writes_baseline_4380.txt": (
        "baseline",
        "the ratchet baseline the truncating-writes test reads as its allowed list, so an edit changes what that test accepts",
    ),
}

# (script path, literal) -> one-line reason: a `.py` literal a domain script that makes a load-by-path call names but never loads (#5007, D3).
# An entry that no longer matches any (script, literal) is STALE and is reported (exit 1).
GATE_INPUT_EXEMPTIONS: dict[tuple[str, str], str] = {
    ("src/engram/tools/scan-leaks.py", "test_release_cutover.py"): (
        "an entry of the scanner's SKIP_FILES set: a file name it skips while scanning, never loaded or run"
    ),
    ("src/engram/tools/run_touched_tests.py", "__init__.py"): (
        "an existence check of a package marker (`(Path(d) / \"__init__.py\").exists()`) in its module-name collection, never loaded"
    ),
}

# The top-level directories the coverage domain draws from today. A path-shaped argument under one of these that is neither an existing file
# nor a directory argument is UNRESOLVED (reported, exit 1). A path under any other root is outside the domain and is not reported.
WATCHED_ROOTS: tuple[str, ...] = ("tools", "src", "tests", "deploy", ".github")

# Used only to word the suggested CODEOWNERS line when the `/.github/` rule cannot be read for its owners.
FALLBACK_OWNERS: tuple[str, ...] = ("@kepler-somnium", "@borges-funes")

# The place string of an unowned DECLARED gate input in Report.uncovered (it is not a workflow reference).
DECLARED_PLACE = "declared gate input"


class WorkflowParseError(Exception):
    """A workflow file could not be parsed. The message names the file."""


class EmptyExtractionError(Exception):
    """The workflows directory yields not one repo path. A tool that finds nothing must not report all-covered."""


class CodeownersMissingError(Exception):
    """The CODEOWNERS file is absent. The message names the path."""


@dataclass
class Report:
    """What check() found.

    uncovered             one (path, workflow file name, line number, suggested CODEOWNERS line) per referenced file no rule owns and no
                          exclusion names. The suggested line is `/<path> <owners of the existing /.github/ rule>`. A path referenced from
                          several places is listed once per place.
    stale_exclusions      EXCLUSIONS keys that no workflow references.
    directories           every directory invocation: directory (no trailing slash) -> [(workflow, line)]. REPORTED; not in the coverage domain.
    unlisted_directories  directories (same shape) that are invoked but are not keys of DIRECTORY_INVOCATIONS.
    stale_directories     DIRECTORY_INVOCATIONS keys that no workflow invokes.
    unresolved            path-shaped arguments under WATCHED_ROOTS that are neither an existing file nor a directory argument:
                          path -> [(workflow, line)]. A reference whose link leaves the repository, points at nothing or loops is here.
    symlinks              referenced path that reaches its real file through a symlink -> the real file's repo-relative path. Both are
                          in the coverage domain (an edit to the target does not touch the link's path); an uncovered target is printed
                          "(via <link>)".
    """

    uncovered: list[tuple[str, str, int, str]] = field(default_factory=list)
    stale_exclusions: list[str] = field(default_factory=list)
    directories: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    unlisted_directories: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    stale_directories: list[str] = field(default_factory=list)
    unresolved: dict[str, list[tuple[str, int]]] = field(default_factory=dict)
    symlinks: dict[str, str] = field(default_factory=dict)
    undeclared_inputs: dict[str, list[tuple[str, str]]] = field(default_factory=dict)
    stale_inputs: list[str] = field(default_factory=list)
    stale_input_exemptions: list[tuple[str, str]] = field(default_factory=list)
    suggested_owners: str = ""


# --------------------------------------------------------------------------------------------------------------------------------------
# Reading `run:` blocks out of a workflow, by hand.
# --------------------------------------------------------------------------------------------------------------------------------------
_KEY_RE = re.compile(r"^(?P<indent>[ ]*)(?P<dash>-[ ]+)?(?P<key>[\w.-]+|\"[^\"]*\"|'[^']*'):(?:[ ]+(?P<val>.*?))?[ ]*$")
_BLOCK_HEADER_RE = re.compile(r"^[|>][+-]?\d*[+-]?(?:[ ]+#.*)?$")


@dataclass
class _Block:
    first_line: int  # 1-based workflow line of the first line of `text`
    text: str
    folded: bool  # a `>` scalar: its newlines are spaces, not command boundaries


def _indent_of(line: str) -> int:
    return len(line) - len(line.lstrip(" "))


def _scalar_body(lines: list[str], start: int, key_col: int) -> int:
    """Index one past the last line of the block that starts at `lines[start]`: every following line that is blank or indented past `key_col`."""
    j = start
    while j < len(lines) and (lines[j].strip() == "" or _indent_of(lines[j]) > key_col):
        j += 1
    while j > start and lines[j - 1].strip() == "":
        j -= 1
    return j


def _dedent(lines: list[str]) -> str:
    nonblank = [ln for ln in lines if ln.strip()]
    if not nonblank:
        return ""
    cut = min(_indent_of(ln) for ln in nonblank)
    return "\n".join(ln[cut:] if ln.strip() else "" for ln in lines)


def _unquote_scalar(val: str) -> str:
    if len(val) >= 2 and val[0] == val[-1] and val[0] in "\"'":
        return val[1:-1]
    return val


def _read_workflow(path: Path) -> tuple[list[_Block], list[tuple[int, str]]]:
    """(the `run:` blocks of the workflow, the (line number, text) of every line that is NOT inside a block scalar or a `run:` value).

    Raises WorkflowParseError (the message names the file) when the text cannot be read as a workflow.
    """
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        raise WorkflowParseError(f"{path.name}: cannot read workflow file: {exc}") from exc
    lines = text.splitlines()
    blocks: list[_Block] = []
    structural: list[tuple[int, str]] = []
    i = 0
    while i < len(lines):
        raw = lines[i]
        m = _KEY_RE.match(raw)
        if m is None or raw.lstrip().startswith("#"):
            structural.append((i + 1, raw))
            i += 1
            continue
        key_col = len(m["indent"]) + (len(m["dash"]) if m["dash"] else 0)
        val = (m["val"] or "").strip()
        is_run = _unquote_scalar(m["key"]) == "run"
        if val and _BLOCK_HEADER_RE.match(val):
            end = _scalar_body(lines, i + 1, key_col)
            if is_run:
                blocks.append(_Block(i + 2, _dedent(lines[i + 1 : end]), folded=val.startswith(">")))
            else:
                structural.append((i + 1, raw))
            i = end
            continue
        if is_run and val:
            end = _scalar_body(lines, i + 1, key_col)  # a plain scalar may continue on deeper-indented lines
            if end == i + 1:
                blocks.append(_Block(i + 1, _unquote_scalar(val), folded=False))
            else:
                blocks.append(_Block(i + 1, "\n".join([val] + [ln.strip() for ln in lines[i + 1 : end]]), folded=True))
            i = end
            continue
        structural.append((i + 1, raw))
        i += 1
    _validate(path.name, structural)
    return blocks, structural


def _validate(name: str, structural: list[tuple[int, str]]) -> None:
    """Refuse text that is not a workflow: a tab in indentation, or flow brackets (`[`, `{`) that never close. Not a YAML parser."""
    stack: list[tuple[str, int]] = []
    pairs = {"]": "[", "}": "{"}
    for lineno, raw in structural:
        if raw.strip().startswith("#"):
            continue
        if raw[: len(raw) - len(raw.lstrip())].count("\t"):
            raise WorkflowParseError(f"{name}:{lineno}: tab character in indentation")
        s = re.sub(r"\$\{\{.*?\}\}", "", raw)
        s = re.sub(r'"(?:\\.|[^"\\])*"|\'[^\']*\'', "", s)
        s = re.sub(r"(^|\s)#.*$", "", s)
        for ch in s:
            if ch in "[{":
                stack.append((ch, lineno))
            elif ch in pairs:
                if not stack or stack[-1][0] != pairs[ch]:
                    raise WorkflowParseError(f"{name}:{lineno}: unbalanced {ch!r}")
                stack.pop()
    if stack:
        raise WorkflowParseError(f"{name}:{stack[-1][1]}: {stack[-1][0]!r} is never closed")


# --------------------------------------------------------------------------------------------------------------------------------------
# Reading a shell block: heredocs, words, commands.
# --------------------------------------------------------------------------------------------------------------------------------------
_HEREDOC_RE = re.compile(r"<<(?!<)-?[ ]*(?:'([A-Za-z_]\w*)'|\"([A-Za-z_]\w*)\"|([A-Za-z_]\w*))")
_LITERAL_PATH_RE = re.compile(r"([\"'])(?P<p>[\w.][\w./-]*)\1")
_SKIP_WORDS = {"if", "then", "else", "elif", "fi", "do", "done", "while", "until", "!", "time", "exec", "sudo", "env", "nohup", "command", "{", "}"}
_PYTHON_RE = re.compile(r"^python(?:\d+(?:\.\d+)*)?$")
_MODULE_RE = re.compile(r"^[A-Za-z_]\w*(?:\.[A-Za-z_]\w*)*$")
_VAR_WORD_RE = re.compile(r"^\$(?:\w+|\{\w+\})$")


def _split_heredocs(block: _Block) -> tuple[str, list[tuple[int, str]]]:
    """(the block text with every heredoc body blanked, [(workflow line, body line)] of the bodies)."""
    out: list[str] = []
    bodies: list[tuple[int, str]] = []
    pending: list[str] = []
    for idx, ln in enumerate(block.text.split("\n")):
        lineno = block.first_line + idx
        if pending:
            if ln.strip() == pending[0]:
                pending.pop(0)
            else:
                bodies.append((lineno, ln))
            out.append("")
            continue
        out.append(ln)
        for m in _HEREDOC_RE.finditer(ln):
            pending.append(m.group(1) or m.group(2) or m.group(3))
    return "\n".join(out), bodies


def _words(text: str, first_line: int, folded: bool):
    """Yield ('word', text, line, multiline) and ('sep', '', line) for a shell block. Tolerant: an unclosed quote runs to the end."""
    n = len(text)
    i = 0
    line = first_line
    cur: list[str] = []
    cur_line = first_line
    multiline = False
    started = False

    def flush():
        nonlocal cur, started, multiline
        res = None
        if started:
            res = ("word", "".join(cur), cur_line, multiline)
        cur, started, multiline = [], False, False
        return res

    def begin():
        nonlocal started, cur_line
        if not started:
            started = True
            cur_line = line

    while i < n:
        c = text[i]
        if c == "\\":
            nxt = text[i + 1] if i + 1 < n else ""
            if nxt == "\n":
                i += 2
                line += 1
                continue
            begin()
            cur.append(nxt)
            i += 2
            continue
        if c == "\n":
            w = flush()
            if w:
                yield w
            if not folded:
                yield ("sep", "", line)
            line += 1
            i += 1
            continue
        if c in " \t":
            w = flush()
            if w:
                yield w
            i += 1
            continue
        if c == "#" and not started:
            while i < n and text[i] != "\n":
                i += 1
            continue
        if c == "'":
            j = text.find("'", i + 1)
            j = n if j == -1 else j
            seg = text[i + 1 : j]
            begin()
            cur.append(seg)
            multiline = multiline or "\n" in seg
            line += seg.count("\n")
            i = j + 1
            continue
        if c == '"':
            j = i + 1
            while j < n and text[j] != '"':
                j += 2 if text[j] == "\\" else 1
            seg = text[i + 1 : j]
            begin()
            cur.append(seg.replace('\\"', '"'))
            multiline = multiline or "\n" in seg
            line += seg.count("\n")
            i = j + 1
            continue
        if c in ";|&" and not (c == "&" and cur and cur[-1].endswith(">")):
            w = flush()
            if w:
                yield w
            yield ("sep", "", line)
            i += 1
            continue
        if c in "()":
            if c == "(" and cur and cur[-1].endswith("$"):
                cur[-1] = cur[-1][:-1]
            w = flush()
            if w:
                yield w
            yield ("sep", "", line)
            i += 1
            continue
        begin()
        cur.append(c)
        i += 1
    w = flush()
    if w:
        yield w


class _Collector:
    """Classifies every candidate path the extractor meets and accumulates the four categories."""

    def __init__(self, root: Path, wf_name: str):
        self.root = root
        self.wf = wf_name
        self.files: dict[str, list[tuple[str, int]]] = {}
        self.dirs: dict[str, list[tuple[str, int]]] = {}
        self.unresolved: dict[str, list[tuple[str, int]]] = {}
        self.symlinks: dict[str, str] = {}
        self.requirements: dict[str, list[tuple[str, int]]] = {}

    def _requirements(self, words: list[tuple[str, int, bool]]) -> None:
        """D2: a file named after `-r`, `--requirement` or `--requirement=` anywhere in a command. Only an existing file counts: `jq -r .state` and
        `read -r line` carry the flag with no file."""
        for i, (w, ln, _) in enumerate(words):
            if w in ("-r", "--requirement") and i + 1 < len(words):
                val, vln = words[i + 1][0], words[i + 1][1]
            elif w.startswith("--requirement="):
                val, vln = w.split("=", 1)[1], ln
            else:
                continue
            tok = val.removeprefix("./")
            if not tok or "$" in tok or tok.startswith(("/", "~", "-")):
                continue
            if (self.root / tok).is_file():
                self._add(self.requirements, os.path.normpath(tok).replace(os.sep, "/"), (self.wf, vln))

    def _add_file(self, rel: str, place: tuple[str, int]) -> None:
        """The one place a FILE reference is recorded, whatever form named it. CODEOWNERS matches the path that changes in a diff, and an edit to
        a symlink's real target does not touch the link's path. So when `rel` reaches its real file through a symlink (the file itself, or any
        parent directory), BOTH are recorded: the link path (retargeting it changes what runs) and the real target, with the same place.
        A link that leaves the repository, points at nothing, or loops is UNRESOLVED, never dropped."""
        try:
            real = (self.root / rel).resolve()
            real_rel = real.relative_to(self.root.resolve()).as_posix()
            is_file = real.is_file()
        except (OSError, RuntimeError, ValueError):  # ValueError: outside the repository root
            self._add(self.unresolved, rel, place)
            return
        if not is_file:
            self._add(self.unresolved, rel, place)
            return
        self._add(self.files, rel, place)
        if real_rel != rel:
            self._add(self.files, real_rel, place)
            self.symlinks[rel] = real_rel

    @staticmethod
    def _add(bucket: dict, key: str, place: tuple[str, int]) -> None:
        places = bucket.setdefault(key, [])
        if place not in places:
            places.append(place)

    def candidate(self, token: str, line: int, literal: bool = False) -> None:
        tok = token.split("::", 1)[0]
        if tok.startswith("./"):
            tok = tok[2:]
        if not tok or "$" in tok or tok.startswith(("/", "~", "-")) or any(ch in tok for ch in " \t\n`(){};&|<>=,"):
            return
        trailing = tok.endswith("/") and "/" in tok.rstrip("/") + "/"
        norm = tok.rstrip("/")
        if not norm or norm in (".", ".."):
            return
        target = self.root / norm
        place = (self.wf, line)
        if target.is_dir() or trailing:
            if not literal:
                self._add(self.dirs, norm, place)
            return
        if target.is_file():
            self._add_file(norm, place)
            return
        if "/" in norm and norm.split("/", 1)[0] in WATCHED_ROOTS:
            self._add(self.unresolved, norm, place)

    def literal_scan(self, text: str, first_line: int) -> None:
        """A path that is the whole content of a quoted string in inline python (also `git show`-less shell strings in heredocs)."""
        for m in _LITERAL_PATH_RE.finditer(text):
            p = m["p"]
            if "/" not in p or p.split("/", 1)[0] not in WATCHED_ROOTS:
                continue
            self.candidate(p, first_line + text.count("\n", 0, m.start()), literal=True)

    def command(self, words: list[tuple[str, int, bool]]) -> None:
        self._requirements(words)
        k = 0
        while k < len(words):
            w = words[k][0]
            if w in _SKIP_WORDS or re.match(r"^[A-Za-z_]\w*=", w):
                k += 1
            elif w == "timeout":
                k += 2
            else:
                break
        words = words[k:]
        if not words:
            return
        cmd, cmd_line, _ = words[0]
        base = cmd.rsplit("/", 1)[-1]
        rest = words[1:]
        if _PYTHON_RE.match(base) or base in ("bash", "sh"):
            self._interpreter(base, rest)
        elif base in ("pytest", "py.test"):
            self._pytest_args(rest)
        elif base == "git":
            self._git(rest)
        elif _VAR_WORD_RE.match(cmd):  # `$PYTHON tools/x.py`, `${PY} ...`, `"$PY" ...`: an interpreter the shell fills in
            self._variable_interpreter(rest)
        elif "/" in cmd or cmd.startswith("."):
            self.candidate(cmd, cmd_line)

    def _pytest_args(self, rest: list[tuple[str, int, bool]]) -> None:
        for w, ln, _ in rest:
            if not w.startswith("-"):
                self.candidate(w, ln)

    def _interpreter(self, base: str, rest: list[tuple[str, int, bool]]) -> None:
        is_python = base not in ("bash", "sh")
        i = 0
        while i < len(rest):
            w, ln, _ = rest[i]
            if w == "-m" and is_python:
                mod = rest[i + 1][0] if i + 1 < len(rest) else ""
                if mod in ("pytest", "py.test"):
                    self._pytest_args(rest[i + 2 :])
                else:
                    self._module(mod, rest[i + 1][1] if i + 1 < len(rest) else ln)
                return
            if w == "-c":
                if is_python and i + 1 < len(rest):
                    code = rest[i + 1][0]
                    self.literal_scan(code, rest[i + 1][1])
                    if "pytest.main" in code:  # `python -c "...pytest.main(sys.argv[1:])" <paths>`: the arguments are pytest's
                        self._pytest_args(rest[i + 2 :])
                return
            if w in ("-W", "-X") and is_python:
                i += 2
                continue
            if w == "-":
                return
            if w.startswith("-"):
                i += 1
                continue
            self.candidate(w, ln)
            return

    def _variable_interpreter(self, rest: list[tuple[str, int, bool]]) -> None:
        """Read as python reads its arguments: `-m a.b` is a module (see `_module`), `-W`/`-X` take a value, other flags are skipped. The first
        remaining argument, when it is a path under a watched root, is run by the variable's interpreter: a file reference."""
        i = 0
        while i < len(rest):
            w, ln, _ = rest[i]
            if w == "-m":
                if i + 1 < len(rest):
                    self._module(rest[i + 1][0], rest[i + 1][1])
                return
            if w in ("-W", "-X"):
                i += 2
                continue
            if w.startswith("-"):
                i += 1
                continue
            if w.removeprefix("./").split("/", 1)[0] in WATCHED_ROOTS and "/" in w:
                self.candidate(w, ln)
            return

    def _module(self, mod: str, line: int) -> None:
        """`python -m a.b`: when `a` is a watched root, the module is a repo file (`a/b.py`, else the package's `a/b/__main__.py`, which is what
        `python -m` runs for a package). A watched-root module that exists as neither is UNRESOLVED, never dropped. Any other module (`pytest`
        is handled by the caller; `coverage`, `pip`) is not a repo file."""
        if not _MODULE_RE.match(mod) or mod.split(".", 1)[0] not in WATCHED_ROOTS:
            return
        rel = mod.replace(".", "/")
        for cand in (rel + ".py", rel + "/__main__.py"):
            if (self.root / cand).is_file():
                self._add_file(cand, (self.wf, line))
                return
        self._add(self.unresolved, rel + ".py", (self.wf, line))

    def _git(self, rest: list[tuple[str, int, bool]]) -> None:
        sub = next((j for j, (w, _, _) in enumerate(rest) if not w.startswith("-")), None)
        if sub is None or rest[sub][0] != "show":
            return
        for w, ln, _ in rest[sub + 1 :]:
            if ":" in w and not w.startswith("-"):
                self.candidate(w.rsplit(":", 1)[1], ln)


def _scan_workflow(path: Path, root: Path) -> _Collector:
    blocks, _ = _read_workflow(path)
    col = _Collector(root, path.name)
    for block in blocks:
        text, bodies = _split_heredocs(block)
        for lineno, body_line in bodies:
            col.literal_scan(body_line, lineno)
        words: list[tuple[str, int, bool]] = []
        skip_next = False
        for kind, w, ln, *ml in _words(text, block.first_line, block.folded):
            if kind == "sep":
                col.command(words)
                words, skip_next = [], False
                continue
            if skip_next:
                skip_next = False
                continue
            if re.match(r"^\d*[<>]", w):  # a redirection: drop it and, when the target is the next word, that word too
                skip_next = bool(re.match(r"^\d*[<>]+$", w))
                continue
            words.append((w, ln, bool(ml and ml[0])))
        col.command(words)
    return col


def _scan_all(workflows_dir) -> tuple[dict, dict, dict, dict, dict]:
    wf_dir = Path(workflows_dir)
    root = wf_dir.resolve().parent.parent
    files: dict[str, list[tuple[str, int]]] = {}
    dirs: dict[str, list[tuple[str, int]]] = {}
    unresolved: dict[str, list[tuple[str, int]]] = {}
    symlinks: dict[str, str] = {}
    requirements: dict[str, list[tuple[str, int]]] = {}
    paths = sorted(list(wf_dir.glob("*.yml")) + list(wf_dir.glob("*.yaml"))) if wf_dir.is_dir() else []
    if not paths:
        raise EmptyExtractionError(f"{wf_dir}: no workflow files found")
    for p in paths:
        col = _scan_workflow(p, root)
        for dest, src in ((files, col.files), (dirs, col.dirs), (unresolved, col.unresolved), (requirements, col.requirements)):
            for key, places in src.items():
                for place in places:
                    _Collector._add(dest, key, place)
        symlinks.update(col.symlinks)
    if not (files or dirs or unresolved):
        raise EmptyExtractionError(f"{wf_dir}: the workflows' run blocks name no repo path; refusing to report all-covered")
    return files, dirs, unresolved, symlinks, requirements


def extract_references(workflows_dir) -> dict[str, list[tuple[str, int]]]:
    """Repo-relative FILE path -> [(workflow file name, line number)] for every file a `run:` block invokes.

    The line number is the line of the workflow file on which the path appears. A leading `./` is not part of the key. Test files a workflow
    runs ARE in the domain. Paths in comments, `paths:` filters, `env:` values and echo strings are not invocations and are not extracted.
    Directories are not files: they come from extract_directory_invocations(). A path that is neither (see Report.unresolved) is not here.

    Raises WorkflowParseError (the message names the file) when a workflow cannot be parsed, and EmptyExtractionError when the workflows
    name no repo path at all.
    """
    return _scan_all(workflows_dir)[0]


def extract_directory_invocations(workflows_dir) -> dict[str, list[tuple[str, int]]]:
    """Directories a `run:` block invokes (e.g. `pytest tests/ src/forum/tests/`) -> [(workflow file name, line number)]. Keys carry no
    trailing slash. Reported only."""
    return _scan_all(workflows_dir)[1]


def extract_unresolved(workflows_dir) -> dict[str, list[tuple[str, int]]]:
    """Path-shaped arguments under WATCHED_ROOTS that are neither an existing file nor a directory argument -> [(workflow, line)]."""
    return _scan_all(workflows_dir)[2]


# --------------------------------------------------------------------------------------------------------------------------------------
# CODEOWNERS.
# --------------------------------------------------------------------------------------------------------------------------------------
def parse_codeowners(path) -> list[tuple[str, list[str]]]:
    """(pattern, owners) per rule, in file order; comments and blank lines are skipped. A rule with no owners has an empty owners list.

    Raises CodeownersMissingError (the message names the path) when the file is absent.
    """
    p = Path(path)
    try:
        text = p.read_text(encoding="utf-8")
    except FileNotFoundError as exc:
        raise CodeownersMissingError(f"CODEOWNERS file not found: {p}") from exc
    except (OSError, UnicodeDecodeError) as exc:
        raise CodeownersMissingError(f"CODEOWNERS file unreadable: {p}: {exc}") from exc
    rules: list[tuple[str, list[str]]] = []
    for raw in text.splitlines():
        s = raw.strip()
        if not s or s.startswith("#"):
            continue
        toks = s.split()
        owners: list[str] = []
        for t in toks[1:]:
            if t.startswith("#"):
                break
            owners.append(t)
        rules.append((toks[0], owners))
    return rules


def _pattern_regex(pattern: str) -> re.Pattern:
    s = pattern
    anchored = s.startswith("/")
    if anchored:
        s = s[1:]
    dir_only = s.endswith("/")
    if dir_only:
        s = s[:-1]
    if "/" in s:
        anchored = True
    parts = s.split("/")
    out: list[str] = []
    for i, seg in enumerate(parts):
        last = i == len(parts) - 1
        if seg == "**":
            out.append(".*" if last else "(?:.*/)?")
            continue
        out.append("".join("[^/]*" if ch == "*" else "[^/]" if ch == "?" else re.escape(ch) for ch in re.sub(r"\*+", "*", seg)) + ("" if last else "/"))
    body = "".join(out)
    prefix = "^" if anchored else "^(?:.*/)?"
    # "and everything below" applies to a trailing `/` and to a last segment with no wildcard (it may name a directory). A wildcard last segment
    # (`/tools/*`) matches one path segment only: GitHub's `docs/*` owns docs/x.md and not docs/sub/x.md.
    if dir_only:
        suffix = "/.*$"
    elif any(ch in parts[-1] for ch in "*?"):
        suffix = "$"
    else:
        suffix = "(?:/.*)?$"
    return re.compile(prefix + body + suffix)


def owning_rule(path: str, rules: list[tuple[str, list[str]]]) -> tuple[str, list[str]] | None:
    """The LAST rule in `rules` whose pattern matches the repo-relative `path` (GitHub semantics), or None when no rule matches.

    A matching rule with no owners is still the answer (it un-owns the path); the caller reads its owners list.
    """
    found = None
    for rule in rules:
        if _pattern_regex(rule[0]).match(path):
            found = rule
    return found


# --------------------------------------------------------------------------------------------------------------------------------------
# Gate inputs (#5007): the declared map and the drift rules D1 to D4.
# --------------------------------------------------------------------------------------------------------------------------------------
_TEST_CONFIG_NAMES = ("conftest.py", "pytest.ini", "setup.cfg", "tox.ini", "pyproject.toml")
_LOAD_CALLS = ("spec_from_file_location", "run_path", "SourceFileLoader")
_PY_LITERAL_RE = re.compile(r"^[\w./-]+\.py$")
_TEST_DIRS = ("tests/", "src/forum/tests/")
_FORUM_TESTS = "src/forum/tests"

_COST = "Declaring it means every later change to it needs a code-owner approval; if that cost is wrong for this file, say so on issue #5007 instead."
_FOUND = {
    "D1": "a test-run config file, found walking the {where}",
    "D2": "named after -r in the workflow at {where}",
    "D3": "a script that loads by path names it, at {where}",
    "D4": "imported by {where}",
}
_WHY = {
    "D1": "It configures how a gate's tests run, so an edit to it can change that gate's result.",
    "D2": "A gate installs from it, so an edit to it can change what that gate runs against.",
    "D3": "A script a gate runs loads it by file path, so an edit to it changes what that script executes.",
    "D4": "A gate's test imports it, so an edit to it can change that gate's result.",
}


def _walk_repo(root: Path) -> list[str]:
    """Repo-relative paths (posix) of every file under `root`, dot-directories skipped, symlinked directories not entered. The tree is walked, not
    read from git: a synthetic test repo has no git."""
    out: list[str] = []
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = sorted(d for d in dirnames if not d.startswith("."))
        rel_dir = os.path.relpath(dirpath, root)
        for name in sorted(filenames):
            out.append(name if rel_dir == "." else f"{rel_dir}/{name}".replace(os.sep, "/"))
    return out


def _is_test_module(rel: str) -> bool:
    name = rel.rsplit("/", 1)[-1]
    return name == "conftest.py" or (name.startswith("test_") and name.endswith(".py"))


def _is_test_helper_path(rel: str) -> bool:
    return rel.startswith(_TEST_DIRS) and rel.endswith(".py") and not _is_test_module(rel)


def _parse(path: Path) -> ast.AST | None:
    try:
        return ast.parse(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, SyntaxError, ValueError):
        return None


def _call_name(node: ast.Call) -> str:
    f = node.func
    return f.id if isinstance(f, ast.Name) else f.attr if isinstance(f, ast.Attribute) else ""


def _path_literals(tree: ast.AST) -> list[tuple[str, int]]:
    """Every string literal that is the whole of a `.py` file name or path, with its first line."""
    seen: dict[str, int] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Constant) and isinstance(node.value, str) and _PY_LITERAL_RE.match(node.value):
            seen.setdefault(node.value, node.lineno)
    return sorted(seen.items(), key=lambda kv: kv[1])


def _resolve_literal(root: Path, script: str, literal: str, py_files: list[str]) -> str | None:
    """The existing repo file a `.py` literal names: exactly as a repo path, relative to the script's directory, or by a UNIQUE suffix match
    among the repo's .py files. A symlink resolves to its real file, whose path is the one that changes in a diff. None when it names no file."""
    lit = literal.removeprefix("./")
    script_dir = script.rsplit("/", 1)[0] if "/" in script else ""
    for cand in (lit, f"{script_dir}/{lit}" if script_dir else lit):
        norm = os.path.normpath(cand).replace(os.sep, "/")
        if norm.startswith("..") or not (root / norm).is_file():
            continue
        try:
            return (root / norm).resolve().relative_to(root.resolve()).as_posix()
        except ValueError:
            continue
    matches = [f for f in py_files if f == lit or f.endswith("/" + lit.lstrip("/"))]
    return matches[0] if len(matches) == 1 else None


def _imported_modules(tree: ast.AST) -> list[tuple[int, str, int]]:
    """(relative level, dotted name, line) for every import in the tree. `from a import b` yields both `a` and `a.b`, since `b` may be a module."""
    out: list[tuple[int, str, int]] = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            out += [(0, a.name, node.lineno) for a in node.names]
        elif isinstance(node, ast.ImportFrom):
            base = node.module or ""
            if base:
                out.append((node.level, base, node.lineno))
            out += [(node.level, f"{base}.{a.name}" if base else a.name, node.lineno) for a in node.names if a.name != "*"]
    return out


def _resolve_module(root: Path, importer: str, level: int, dotted: str) -> str | None:
    """The repo file a module name reaches from `importer`: the importer's directory, tests/, src/forum/tests/, then the repo root (a relative
    import uses only the importer's directory, `level - 1` up). `a/b.py`, else `a/b/__init__.py`."""
    parts = dotted.split(".")
    importer_dir = importer.rsplit("/", 1)[0] if "/" in importer else ""
    if level:
        base = importer_dir
        for _ in range(level - 1):
            base = base.rsplit("/", 1)[0] if "/" in base else ""
        roots = [base]
    else:
        roots = [importer_dir, "tests", _FORUM_TESTS, ""]
    for r in roots:
        stem = "/".join(([r] if r else []) + parts)
        for cand in (stem + ".py", stem + "/__init__.py"):
            if (root / cand).is_file() and not (root / cand).is_symlink():
                return cand
    return None


def _drift(root: Path, files: dict, symlinks: dict, requirements: dict) -> tuple[dict, set]:
    """Run D1 to D4. Returns (path -> [(rule, where)] for every file a rule found, the set of (script, literal) pairs D3 matched). D3 leaves out
    what GATE_INPUTS declares and GATE_INPUT_EXEMPTIONS exempts; the caller filters the rest against GATE_INPUTS."""
    found: dict[str, list[tuple[str, str]]] = {}

    def note(path: str, rule: str, where: str) -> None:
        places = found.setdefault(path, [])
        if (rule, where) not in places:
            places.append((rule, where))

    all_files = _walk_repo(root)
    for rel in all_files:  # D1
        if rel.rsplit("/", 1)[-1] in _TEST_CONFIG_NAMES:
            note(rel, "D1", "repo tree")
    for rel, places in requirements.items():  # D2
        for wf, line in places:
            note(rel, "D2", f"{wf}:{line}")
    py_files = [f for f in all_files if f.endswith(".py") and not (root / f).is_symlink()]
    matched: set[tuple[str, str]] = set()
    # D3: a load-by-path domain script is a NON-TEST file the workflows' extraction references. A symlink's real file is scanned, so a script is
    # not read twice. A literal that resolves to a file already in the #5000 domain (an extracted reference, so already required to be owned)
    # passes: it is not a new input.
    for script in sorted(files):
        if not script.endswith(".py") or script in symlinks or _is_test_module(script) or script.startswith(_TEST_DIRS):
            continue
        tree = _parse(root / script)
        if tree is None or not any(isinstance(n, ast.Call) and _call_name(n) in _LOAD_CALLS for n in ast.walk(tree)):
            continue
        for literal, line in _path_literals(tree):
            target = _resolve_literal(root, script, literal, py_files)
            if target is None:
                continue
            matched.add((script, literal))
            if target in files:
                continue
            if target not in GATE_INPUTS and (script, literal) not in GATE_INPUT_EXEMPTIONS:
                note(target, "D3", f"{script}:{line}")
    domain_tests = sorted(f for f in files if f.startswith(_TEST_DIRS) and _is_test_module(f) and f not in symlinks)  # D4
    helpers: set[str] = set()
    queue: list[str] = list(domain_tests)
    while queue:
        importer = queue.pop(0)
        tree = _parse(root / importer)
        if tree is None:
            continue
        for level, dotted, line in _imported_modules(tree):
            target = _resolve_module(root, importer, level, dotted)
            if target is None or not _is_test_helper_path(target):
                continue
            note(target, "D4", f"{importer}:{line}")
            if target not in helpers:
                helpers.add(target)
                queue.append(target)
    return found, matched


# --------------------------------------------------------------------------------------------------------------------------------------
# The check.
# --------------------------------------------------------------------------------------------------------------------------------------
def _suggested_owners(rules: list[tuple[str, list[str]]]) -> str:
    for pattern, owners in rules:
        if pattern == "/.github/" and owners:
            return " ".join(owners)
    return " ".join(FALLBACK_OWNERS)


def check(repo_root) -> Report:
    """Run the whole check on the repository at `repo_root` (its `.github/workflows/` and `.github/CODEOWNERS`) and return a Report."""
    root = Path(repo_root)
    rules = parse_codeowners(root / ".github" / "CODEOWNERS")
    files, dirs, unresolved, symlinks, requirements = _scan_all(root / ".github" / "workflows")
    owners = _suggested_owners(rules)
    report = Report(directories=dirs, unresolved=unresolved, symlinks=symlinks, suggested_owners=owners)
    for path in sorted(files):
        if path in EXCLUSIONS:
            continue
        rule = owning_rule(path, rules)
        if rule is not None and rule[1]:
            continue
        for wf, line in files[path]:
            report.uncovered.append((path, wf, line, f"/{path} {owners}"))
    report.stale_exclusions = sorted(p for p in EXCLUSIONS if p not in files)
    report.unlisted_directories = {d: places for d, places in sorted(dirs.items()) if d not in DIRECTORY_INVOCATIONS}
    report.stale_directories = sorted(d for d in DIRECTORY_INVOCATIONS if d not in dirs)
    # Gate inputs (#5007). A declared path must exist, and must be owned: an unowned one is reported in `uncovered` with the place
    # (DECLARED_PLACE, 0), unless a workflow already references it and it was reported above.
    already = {u[0] for u in report.uncovered}
    for path in sorted(GATE_INPUTS):
        if not (root / path).is_file():
            report.stale_inputs.append(path)
            continue
        rule = owning_rule(path, rules)
        if (rule is None or not rule[1]) and path not in already:
            report.uncovered.append((path, DECLARED_PLACE, 0, f"/{path} {owners}"))
    found, matched = _drift(root, files, symlinks, requirements)
    report.undeclared_inputs = {p: places for p, places in sorted(found.items()) if p not in GATE_INPUTS}
    report.stale_input_exemptions = sorted(k for k in GATE_INPUT_EXEMPTIONS if k not in matched)
    return report


def _places(places: list[tuple[str, int]]) -> str:
    return ", ".join(f"{wf}:{line}" for wf, line in places)


def _print_report(report: Report) -> None:
    print(f"CODEOWNERS coverage (#5000): {len(report.directories)} directory invocation(s) reported apart, not in the coverage domain")
    for d, places in sorted(report.directories.items()):
        print(f"  directory {d}  ({_places(places)})")
    workflow_uncovered = [u for u in report.uncovered if u[1] != DECLARED_PLACE]
    if workflow_uncovered:
        print(f"\nUNCOVERED: {len(workflow_uncovered)} reference(s) to a file no CODEOWNERS rule owns. Add the line to .github/CODEOWNERS:")
        for path, wf, line, suggestion in report.uncovered:
            if wf == DECLARED_PLACE:
                continue
            links = sorted(link for link, target in report.symlinks.items() if target == path)
            via = f" (via {', '.join(links)})" if links else ""
            print(f"  {wf}:{line}  {path}{via}\n      {suggestion}")
    declared_unowned = [u for u in report.uncovered if u[1] == DECLARED_PLACE]
    if declared_unowned:
        print(f"\nDECLARED GATE INPUTS NO CODEOWNERS RULE OWNS: {len(declared_unowned)} (#5007). Add the line to .github/CODEOWNERS. {_COST}")
        for path, _wf, _line, suggestion in declared_unowned:
            print(f"  {path}\n      {suggestion}")
    if report.undeclared_inputs:
        print(
            f"\nUNDECLARED GATE INPUTS (#5007): {len(report.undeclared_inputs)} file(s) a gate depends on that GATE_INPUTS does not declare. To declare "
            "one, add it to GATE_INPUTS in tools/codeowners_coverage.py and add the line below it to .github/CODEOWNERS."
        )
        for path, places in report.undeclared_inputs.items():
            print(f"  {path}")
            for rule, where in places:
                print(f"      found by {rule}: {_FOUND[rule].format(where=where)}")
            print(f"      {' '.join(_WHY[r] for r in sorted({r for r, _ in places}))} {_COST}")
            print(f"      /{path} {report.suggested_owners}")
    if report.stale_inputs:
        print("\nSTALE GATE INPUTS: declared in GATE_INPUTS but not in the tree; remove them from GATE_INPUTS (and drop their CODEOWNERS line):")
        for p in report.stale_inputs:
            print(f"  {p}")
    if report.stale_input_exemptions:
        print("\nSTALE GATE INPUT EXEMPTIONS: no domain script that loads by path names these any more; remove them from GATE_INPUT_EXEMPTIONS:")
        for script, literal in report.stale_input_exemptions:
            print(f"  {script}  {literal}")
    if report.stale_exclusions:
        print("\nSTALE EXCLUSIONS: no workflow references these any more; remove them from EXCLUSIONS:")
        for p in report.stale_exclusions:
            print(f"  {p}")
    if report.unlisted_directories:
        print("\nUNLISTED DIRECTORY INVOCATIONS: add each to DIRECTORY_INVOCATIONS with a one-line reason, or name the files instead:")
        for d, places in report.unlisted_directories.items():
            print(f"  {d}  ({_places(places)})")
    if report.stale_directories:
        print("\nSTALE DIRECTORY ENTRIES: no workflow invokes these any more; remove them from DIRECTORY_INVOCATIONS:")
        for d in report.stale_directories:
            print(f"  {d}")
    if report.unresolved:
        print("\nUNRESOLVED PATHS: path-shaped, under a watched root, but neither an existing file nor a directory argument, or a symlink to nowhere or out of the repo:")
        for p, places in sorted(report.unresolved.items()):
            print(f"  {p}  ({_places(places)})")


def main(argv: list[str] | None = None) -> int:
    """CLI. `--repo-root PATH` names the repository (default: the repository this file is in). Returns the exit code (see the module docstring)."""
    ap = argparse.ArgumentParser(description="Check that every repo file the workflows run is owned in .github/CODEOWNERS (#5000).")
    ap.add_argument("--repo-root", default=str(Path(__file__).resolve().parent.parent), help="the repository to check (default: this file's repository)")
    args = ap.parse_args(argv)
    try:
        report = check(args.repo_root)
    except (WorkflowParseError, EmptyExtractionError, CodeownersMissingError) as exc:
        print(f"codeowners_coverage: {exc}", file=sys.stderr)
        return 2
    _print_report(report)
    failed = bool(
        report.uncovered
        or report.stale_exclusions
        or report.unlisted_directories
        or report.stale_directories
        or report.unresolved
        or report.undeclared_inputs
        or report.stale_inputs
        or report.stale_input_exemptions
    )
    if failed:
        print("\ncodeowners_coverage: FAIL", file=sys.stderr)
        return 1
    print("\ncodeowners_coverage: OK")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
