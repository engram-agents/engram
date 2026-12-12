#!/usr/bin/env python3
"""tools/engramd_batch_a_acceptance.py -- the Batch A acceptance script (part of #2652).

Batch A is the set of read-side tool flags (`engramd.<tool>_reads_via_owner`, and the one write-side
`regen_embeddings_via_owner`) that move a tool's store access to the engramd owner. A seat may turn a Batch A
flag ON only after this script has run on that seat's own store and every tool it could run said PASS.

For ONE seat the script
  1. takes ONE snapshot of the seat's store through the SQLite backup API (read side only) into a scratch
     directory it created,
  2. runs every Batch A tool twice, flag OFF and flag ON, each run on its OWN fresh copy of that one
     snapshot in a scratch ENGRAM_HOME (so a tool that writes in its OFF run cannot change what its ON run
     reads),
  3. compares the two runs, and counts the direct opens of the store copy made by the ON run,
  4. writes one report (stdout, and `--report <path>` as JSON).

The contract (the design seat's ruling on #2652):
  C1  Never the live store. Both paths are resolved with realpath; the script REFUSES (exit 2, named reason)
      before any tool runs when the scratch directory, or anything a tool's argv names, resolves to the seat's
      live home or live knowledge.db. Some Batch A tools write (`regen_embeddings`, `backup`). `--report` is
      held to the same rule: a report path (realpath) that is the live store or one of its -wal/-shm/-journal
      siblings, lies anywhere inside the live home, is an existing non-regular file, is a hard link (same
      device and inode) to the store, a sibling or a top-level file of the live home, has a parent directory
      that does not exist, or lies inside a scratch directory this run deletes is refused (exit 2) before the
      scratch directory is made or any tool runs.
  C2  Per tool: OFF and ON outputs are equal (stdout and exit code byte for byte after the tool's NAMED
      normalisations; a tool that writes artifacts also has them compared, and every declared artifact must
      EXIST and be non-empty in BOTH runs: one missing, zero-byte or an empty directory on either side is FAIL
      naming the artifact and the run) AND the ON run makes 0 direct opens of the store copy.
  C3  Positive verdicts only: PASS / FAIL / CONTROL-SILENT / SKIPPED-with-reason. A flag absent from the
      tree under test is SKIPPED, never PASS. A crash is FAIL with its stderr tail. Exit 0 only if every
      non-skipped tool is PASS (and at least one was). CONTROL-SILENT is not a PASS: it is a tool whose
      outputs are equal and whose ON run made 0 direct opens, but whose OFF run (the instrument's positive
      control) also made 0, so this run cannot show the counter would have seen an open. Check that tool by
      hand. Every FAIL condition outranks it.
  C4  One report: seat, SQLite build, deployed tag, the flag list read from the live seat config, and one
      line per tool (verdict, equality basis, open count).

THE INSTRUMENT. Opens are counted by the `sqlite3.connect` audit event -- the instrument the earlier
per-flag checks use (tools/engramd_a6_latency.py: `_audit_open_hook` / `_counting_store_opens`, realpath
match of the connect argument against the store copy). A tool runs as a child process, so the hook is
installed INSIDE each child: a `sitecustomize` module in a scratch directory on the child's PYTHONPATH
installs it at interpreter start (so it also reaches a Python process a shell tool starts) and appends one
line per matching open to a file the parent reads. `_store_path_of` below is a copy of the a6 function of the
same name (copied, not imported: this script must not break if that private helper is renamed).

An instrument that cannot say no is not evidence, so two controls ride on every tool:
  * the hook writes an `armed` line when it installs; a run with no `armed` line was not watched, and the
    verdict is FAIL "opens not countable by the instrument" -- never a PASS on a count of zero. That is also
    what a non-Python tool (a shell script that starts no Python) gets. A shell tool that reads the store
    with the `sqlite3` command-line binary is invisible to the hook even when it starts Python elsewhere:
    it is FAIL before it runs.
  * the OFF run is the positive control: a tool whose OFF run the instrument never saw open the store is
    FAIL ("ON == 0 proves nothing").

THE OWNER. A tool that needs the owner (`needs_owner`) gets a scratch owner (the tree's `engramd_owner.py`)
on the scratch ENGRAM_HOME for its ON run, started after the fresh copy is in place and stopped (SIGTERM,
wait, kill) when the run ends: replacing the store file under a running owner would displace it. The seat's
own owner is never contacted (the socket lives under the scratch home). If it cannot serve, the tool is FAIL
"scratch owner did not serve".

STATED LIMITS (what a PASS does not cover):
  * stderr is never compared. It carries timing and paths that differ between any two runs; it is kept only
    as the tail shown for a FAIL.
  * The open counter arms once per Python process. Each tool runs with PYTHONPATH set to a scratch directory
    holding a `sitecustomize` module, so the interpreter imports it at start-up and the hook installs; a
    Python the tool starts inherits that environment and arms too. A Python child escapes the counter only
    when it is started with -I (isolated mode: ignores PYTHONPATH, so the hook is never found), with -S
    (no `site`, so no sitecustomize import), or with PYTHONPATH or the environment cleared. Opens made in such
    a child are not counted; one armed process anywhere in a run is enough for the "armed" control. Checked
    by grep in the fifteen shipped tool files (anchoring_report, quote_quality_survey and store_read included; store_read and its
    shared helper _owner_read start no subprocess at all) and the shell scripts under tools/engram-pkg and
    engram-fix-git-backup.sh: none starts Python with -I/-S or a cleared environment (the only
    subprocess in them that sets an environment is the backup tool's git call, which extends os.environ and
    starts no Python). Modules the tools import were not searched.
  * For the tools that write the store (`regen_embeddings`, `backup`) the resulting store state is not
    compared, only the output they print and the artifacts they declare.

SIGNALS. SIGTERM and SIGINT stop the run through the same cleanup as any other exit: the running tool's
process group is killed, the scratch owner is stopped and the scratch directory is removed (exit 143 / 130).
A further SIGTERM / SIGINT while that cleanup runs is ignored, so it cannot cut the cleanup short.

    python tools/engramd_batch_a_acceptance.py [--tree ROOT] [--live-home DIR] [--report PATH]
                                               [--only FLAG[,FLAG...]] [--python PATH] [--timeout S]
                                               [--scratch-base DIR] [--keep-scratch]

  --tree          the plugin/tree root under test (default: <live-home>/marketplace/plugins/engram)
  --live-home     the seat's ENGRAM_HOME (default: the shared resolver's value)
  --table         TEST ONLY: a JSON file that REPLACES the shipped table (see TOOLS for the entry shape)

Exit codes: 0 every non-skipped tool PASS (and one ran); 1 a tool FAILed; 2 refused (C1, a --report path included) or bad input;
3 nothing was verified (every tool SKIPPED); 4 the harness itself failed (snapshot, scratch setup, an OSError or
other unexpected exception outside a tool run; one line, no traceback; a tool that crashes, or whose declared
artifacts cannot be read after it ran, is a FAIL, not a 4);
5 no tool FAILed but at least one is CONTROL-SILENT (not a PASS: check those tools by hand).
When a FAIL and a CONTROL-SILENT both occur, the exit is 1.

`--stress` (the #2652 owner write-path stress test, slice 1; see the STRESS MODE section at the end of this file)
runs S1/S2 on use_reward and advance_moment_cursor against a real scratch owner, with the same C1 refusals and
`--live-home --tree --report --python --scratch-base`, plus `--stress-run-file`, `--stress-ops`, `--stress-scenarios`
and `--stress-seed`. Its exits: 0 PASS (every non-control cell passed and the m1 control was shown red by O1);
1 red; 2 refused; 4 the harness failed (a client or owner that never answers inside its wait is a HarnessError,
exit 4: a hang is never reported as a verdict); 6 NOT A PASS (below the liveness floor); 7 BLIND (a kill whose
marker never appeared, a forced replay with no O6 comparison, a control not shown red by O1, or a campaign with
no cells or without the control cell). The liveness floor is computed after the retry (the fraction of planned calls
acked at any attempt), so NOT A PASS is reachable only when the restarted owner fails to answer the retries
(or, in a test, with the hidden --stress-suppress-retry); it is not a hang detector.
"""
from __future__ import annotations

import argparse
import difflib
import errno
import hashlib
import importlib.util
import json
import os
import random
import re
import shutil
import signal
import socket
import sqlite3
import stat
import subprocess
import sys
import tempfile
import threading
import time
import uuid
from pathlib import Path
from string import Template
from typing import Any, Dict, List, Optional, Tuple

PROG = "engramd_batch_a_acceptance"
REPO_ROOT = Path(__file__).resolve().parent.parent

EXIT_PASS, EXIT_FAIL, EXIT_REFUSED, EXIT_NOTHING, EXIT_HARNESS, EXIT_CONTROL_SILENT = 0, 1, 2, 3, 4, 5

# --- the shipped table ---------------------------------------------------------------------------
#
# One entry per Batch A flag. Fields (all but flag/tool optional):
#   flag          the `engramd.<key>` config key; SKIPPED unless it appears in the tool's file
#   label         optional: the row's name in the report and in --only (default: the flag). Needed only
#                 when two rows share one flag.
#   artifact_normalise  names from NORMALISERS applied to each artifact FILE's text before it is hashed
#   tool          candidate paths relative to the tree root (first that exists wins; the deployed plugin
#                 flattens hooks/claude/ to hooks/)
#   runner        python (default) | bash | exec
#   argv          arguments after the tool path; ${home} ${db} ${work} ${tree} ${python} ${node_id}
#                 ${person_name} (JSON-escaped) are filled in; ${live_db} exists only so a test can prove
#                 the live-store refusal
#   stdin         text fed to the tool (same placeholders)
#   needs_owner   the ON run needs a scratch owner (default true)
#   seed          scratch setup before BOTH runs: "ledger" | "transcripts"
#   artifacts     files/directories (placeholders allowed) hashed after each run and compared
#   compare_stdout  default true; false for a tool whose log text differs ON/OFF by design (see
#                 `stdout_excluded_why`, which must then say why)
#   normalise     names from NORMALISERS (or inline {name, pattern, replacement, why}) applied to stdout
#   also_on       other flags turned ON together with this one in the ON run, for a tool that calls another
#                 flagged tool (study_queue calls the weakest-belief ranking, which follows ITS OWN flag)
#   ok_exits      exit codes that count as "ran" (default [0])
#   off_opens_required  default true (the positive control above)
#
# Invocations were chosen from each tool's own argparse/usage: the read-only deterministic mode where one
# exists (a fixed `--now`, a single node id), otherwise the tool's default run on the scratch copy.
TOOLS: List[Dict[str, Any]] = [
    # backup: the default run writes the dated .sql archive (+ binary copy) into the scratch home's
    # db-backup/. The dry run is NOT used: its ON path pings the owner and prints different text by design.
    {"flag": "backup_reads_via_owner", "tool": ["tools/backup_knowledge_db.py"], "argv": [],
     "normalise": ["backup_binary_stamp"]},
    # prepare reads the named node and writes payload files; the written directory is compared too.
    {"flag": "cohort_dispatch_reads_via_owner", "tool": ["tools/cohort_dispatch.py"],
     "argv": ["prepare", "--ids", "${node_id}", "--out", "${work}/cohort"], "artifacts": ["${work}/cohort"]},
    {"flag": "dream_safety_reads_via_owner", "tool": ["tools/dream_master_batch.py"],
     "argv": ["safety-row", "${node_id}"]},
    # regen loads the embedding model before it looks at the store and has no dry/limit mode: it needs the
    # model cached on this host (HF_HUB_OFFLINE=1 is set for it). Its --json object is the compared output.
    {"flag": "regen_embeddings_via_owner", "tool": ["tools/engram-regenerate-embeddings.py"], "argv": ["--json"]},
    # read-only; with an empty ledger the tool never opens the store, so a scratch ledger naming real
    # lessons of the copy is seeded (both runs) and --now is fixed.
    {"flag": "reconcile_demotions_reads_via_owner", "tool": ["tools/reconcile_lesson_demotions.py"],
     "argv": ["--now", "1800000000"], "seed": ["ledger"]},
    {"flag": "weakest_load_bearing_reads_via_owner", "tool": ["tools/weakest_load_bearing.py"],
     "argv": ["--json", "--n", "5"]},
    # a hook: a UserPromptSubmit payload whose prompt starts with a person node's name (or an unknown one).
    {"flag": "user_identity_reads_via_owner",
     "tool": ["hooks/engram-user-identity-hook.py", "hooks/claude/engram-user-identity-hook.py"],
     "argv": [], "stdin": '{"prompt": "${person_name}: hello"}'},
    # --now fixes the only clock value in the output.
    {"flag": "study_queue_reads_via_owner", "tool": ["tools/study_queue.py"],
     "argv": ["--json", "--n", "3", "--home", "${home}", "--now", "2026-01-01T00:00:00Z"],
     "also_on": ["weakest_load_bearing_reads_via_owner"]},
    # the audit needs transcripts; a scratch one is seeded instead of reading ~/.claude/projects.
    {"flag": "lesson_pattern_audit_reads_via_owner", "tool": ["tools/lesson-pattern-audit.py"],
     "argv": ["--transcript-glob", "${work}/transcripts/*.jsonl", "--transcripts", "3"], "seed": ["transcripts"]},
    {"flag": "inspect_raw_reads_via_owner", "tool": ["tools/inspect_raw.py"], "argv": ["${node_id}"]},
    # the tool is a shell script that starts Python for every store access, so the hook reaches those
    # processes (it uses no sqlite3 binary: checked statically before it runs). Its log text differs ON/OFF
    # by design ("verified: N nodes match" vs "quick_check ok, N nodes"), so the artifacts it writes are
    # the compared output.
    {"flag": "fix_git_backup_reads_via_owner", "tool": ["tools/engram-fix-git-backup.sh"], "runner": "bash",
     "argv": [], "artifacts": ["${home}/knowledge.sql", "${home}/.gitignore"], "compare_stdout": False,
     "stdout_excluded_why": "its progress text differs ON/OFF by design; the dump and .gitignore it writes are compared"},
    # `engram_backup.py verify <store>` stands for the module's CLI flag (its `dump` verb rides the same flag): one
    # owner snapshot is dumped, restored and compared, and the printed line (node count, FTS hits, dump size,
    # statement count) is the compared output. The module sits at the tree root, not under tools/.
    {"flag": "engram_backup_cli_reads_via_owner", "tool": ["engram_backup.py"], "argv": ["verify", "${db}"]},
    {"flag": "scope_export_reads_via_owner", "tool": ["tools/engram-pkg/engram-pkg"],
     "argv": ["scope-export", "--nodes", "${node_id}", "--out", "${work}/pkg", "--name", "batch-a-pkg"],
     "artifacts": ["${work}/pkg/knowledge.sql"], "normalise": ["scope_export_closure_line"]},
    # anchoring_report and quote_quality_survey ride ONE flag through two call sites (the survey loads
    # anchoring_report by path and rebinds three names), so a survey-only fault is caught only by the
    # survey's own comparison: two rows, one flag, told apart by `label`. The json report carries the only
    # clock value (generated_at).
    {"flag": "anchoring_report_reads_via_owner", "tool": ["tools/anchoring_report.py"],
     "argv": ["--format", "json"], "normalise": ["generated_at_field"]},
    # The survey WRITES a judging sheet and key: both go under the scratch work directory (never a live
    # path). The draw is seeded, the same seed both runs (4050 is the tool's own default). The key carries
    # generated_at too, so the artifacts are masked the same way. Exit 3 is ambiguous for this tool (a read
    # failure, or --score-sheet with unread answers): this invocation never scores, so a 3 is a read failure
    # and the FAIL shows the stderr tail.
    {"flag": "anchoring_report_reads_via_owner", "label": "anchoring_report_reads_via_owner:quote_quality_survey",
     "tool": ["tools/quote_quality_survey.py"],
     "argv": ["--format", "json", "--seed", "4050", "--judging-sheet", "${work}/survey-sheet.md",
              "--judging-key", "${work}/survey-key.json"],
     "artifacts": ["${work}/survey-sheet.md", "${work}/survey-key.json"],
     "normalise": ["generated_at_field"], "artifact_normalise": ["generated_at_field"]},
    # store_read.py has three subcommands behind ONE flag, and each reads a different statement, so each is its
    # own row (told apart by `label`), the way anchoring_report and the survey are. It prints its result on
    # stdout and its path label only on stderr, so stdout and exit code are the compared output. `ids` has TWO
    # rows: --since before any real created_at (the whole graph, so the type/status/is_current filters are
    # compared) and --since a fixed mid-history instant (a proper subset on a real graph, so an ON path that
    # dropped or mis-bound the created_at bound would print more ids than OFF and FAIL).
    {"flag": "store_read_reads_via_owner", "label": "store_read_reads_via_owner:ids",
     "tool": ["tools/store_read.py"], "argv": ["ids", "--since", "2000-01-01T00:00:00Z"]},
    {"flag": "store_read_reads_via_owner", "label": "store_read_reads_via_owner:ids-recent",
     "tool": ["tools/store_read.py"], "argv": ["ids", "--since", "2026-09-01T00:00:00Z"]},
    {"flag": "store_read_reads_via_owner", "label": "store_read_reads_via_owner:axiom-count",
     "tool": ["tools/store_read.py"], "argv": ["axiom-count"]},
    {"flag": "store_read_reads_via_owner", "label": "store_read_reads_via_owner:node-count",
     "tool": ["tools/store_read.py"], "argv": ["node-count"]},
    # user-version (#2652 row 43) is the fourth subcommand: flag ON it is one typed `user_version` owner call, not
    # a registered template, and OFF it is a literal PRAGMA on the mode=ro open; the printed integer is compared.
    {"flag": "store_read_reads_via_owner", "label": "store_read_reads_via_owner:user-version",
     "tool": ["tools/store_read.py"], "argv": ["user-version"]},
]

# Named normalisations. Each is named per tool in the table AND in the report, with why.
NORMALISERS: Dict[str, Dict[str, str]] = {
    "backup_binary_stamp": {
        "pattern": r"knowledge-\d{4}-\d{2}-\d{2}T\d{6}Z\.db",
        "replacement": "knowledge-<UTC-second>.db",
        "why": "the rollback binary copy's file name carries the wall-clock second of the run; the rest of "
               "the line (directory, ordering) and the archive line before it (byte and statement counts) "
               "must match",
    },
    "generated_at_field": {
        "pattern": r'("generated_at": )"[^"]*"',
        "replacement": r'\1"<generated_at>"',
        "why": "the report/key carries the wall-clock second of the run; every other field (counts, strata, "
               "the drawn items and their scores) must match byte for byte",
    },
    "scope_export_closure_line": {
        "pattern": r"^scope-export: computing closure from .*$",
        "replacement": "scope-export: computing closure from <source>",
        "why": "the first progress line names the source: the store file OFF, 'an engramd owner snapshot of' "
               "the store ON; the closure and everything after it must match",
    },
}

# --- the instrument ------------------------------------------------------------------------------

# Installed as `sitecustomize` on the children's PYTHONPATH. `_store_path_of` is a copy of
# tools/engramd_a6_latency._store_path_of (see the module docstring).
INSTRUMENT_SRC = '''\
import os, sys
from urllib.parse import unquote_to_bytes

_LOG = os.environ.get("BATCHA_OPEN_LOG")
_TARGET = os.environ.get("BATCHA_TARGET")


def _store_path_of(arg):
    try:
        text = os.fspath(arg)
    except TypeError:
        return None
    if isinstance(text, bytes):
        text = os.fsdecode(text)
    if text == ":memory:":
        return None
    if text.startswith("file:"):
        text = text[len("file:"):]
        for sep in ("?", "#"):
            text = text.split(sep, 1)[0]
        if text.startswith("//"):
            text = text[2:]
            if text.startswith("localhost/"):
                text = text[len("localhost"):]
        text = os.fsdecode(unquote_to_bytes(text))
        if text in ("", ":memory:"):
            return None
    return os.path.realpath(text)


def _append(line):
    try:
        fd = os.open(_LOG, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)
        try:
            os.write(fd, line.encode())
        finally:
            os.close(fd)
    except Exception:
        pass


def _hook(event, args):
    if event != "sqlite3.connect":
        return
    try:  # an audit hook that raises aborts the open it observes: never let this one
        if _store_path_of(args[0]) == _TARGET:
            _append("open %d %s\\n" % (os.getpid(), args[0]))
    except Exception:
        return


if _LOG and _TARGET:
    sys.addaudithook(_hook)
    _append("armed %d\\n" % os.getpid())
'''

# --- small helpers -------------------------------------------------------------------------------


class Refused(Exception):
    """A C1 refusal: the message names the reason."""


class HarnessError(Exception):
    """The script itself could not do its job (snapshot, scratch setup)."""


def _real(path) -> str:
    return os.path.realpath(os.fspath(path))


def _under(child: str, parent: str) -> bool:
    return child == parent or child.startswith(parent.rstrip(os.sep) + os.sep)


def _overlap(a: str, b: str) -> bool:
    return _under(a, b) or _under(b, a)


def _tail(text: str, limit: int = 1500) -> str:
    text = (text or "").strip()
    return text if len(text) <= limit else "..." + text[-limit:]


def _load_owner_read():
    """The shared owner-read helper (tools/_owner_read.py): the ONE ENGRAM_HOME definition (#3863). The repo
    root is appended (never inserted, #2565) so `tools` resolves as it does under pytest."""
    if str(REPO_ROOT) not in sys.path:
        sys.path.append(str(REPO_ROOT))
    from tools import _owner_read as owner_read
    return owner_read


# --- "absent" versus "could not be checked" ------------------------------------------------------
#
# `Path.is_file()` / `Path.is_dir()` answered False for a path that is MISSING and raised for one that could not
# be CHECKED (EACCES under an unsearchable directory) up to Python 3.12; 3.14 answers False for both, so a
# harness built on them reports an unreadable tree as a missing tool (SKIPPED, exit 3) instead of a harness
# failure (exit 4). The helpers below classify with `os.stat` and branch on the errno only, so every interpreter
# gives the 3.12 answer. The boundary is the one `engramd_a6_latency._classify_real_store` uses (copied, not
# imported: that is a private helper of another tool): the errnos pathlib used to swallow mean "absent"; any
# other OSError propagates to the caller.

_ABSENT_ERRNOS = frozenset({errno.ENOENT, errno.ENOTDIR, errno.EBADF, errno.ELOOP})


def _stat_or_absent(path: Path) -> Optional[os.stat_result]:
    """os.stat(path) (follows symlinks), or None when the path is absent. Any other OSError propagates."""
    try:
        return os.stat(path)
    except OSError as exc:
        if exc.errno in _ABSENT_ERRNOS:
            return None
        raise


def _is_file(path: Path) -> bool:
    st = _stat_or_absent(path)
    return st is not None and stat.S_ISREG(st.st_mode)


def _is_dir(path: Path) -> bool:
    st = _stat_or_absent(path)
    return st is not None and stat.S_ISDIR(st.st_mode)


def _deployed_tag(live_home: Path) -> str:
    try:
        for line in (live_home / ".deployed-version").read_text(errors="replace").splitlines():
            if line.startswith("alpha_tag="):
                return line.split("=", 1)[1].strip() or "unknown"
    except OSError:
        pass
    return "unknown"


def _flags_on(live_home: Path, tree: Path) -> Optional[List[str]]:
    """The ON owner flags of the LIVE seat config, from the same function `engramd_owner_flags.py --names`
    prints (`owner_flags_on`). Reported only; nothing here is flipped. None when no copy of the module exists."""
    import importlib.util
    for cand in (tree / "engramd_owner_flags.py", REPO_ROOT / "src" / "engram" / "engramd_owner_flags.py"):
        try:
            if not cand.is_file():
                continue
            spec = importlib.util.spec_from_file_location("_batcha_owner_flags", cand)
            mod = importlib.util.module_from_spec(spec)
            spec.loader.exec_module(mod)
            return list(mod.owner_flags_on(live_home / "config.json"))
        except Exception:
            continue
    return None


def _sqlite_version(python: str) -> str:
    if os.path.realpath(python) == os.path.realpath(sys.executable):
        return sqlite3.sqlite_version
    try:
        out = subprocess.run([python, "-c", "import sqlite3; print(sqlite3.sqlite_version)"],
                             capture_output=True, text=True, timeout=30)
        return out.stdout.strip() or "unknown"
    except Exception:
        return "unknown"


# --- the table, the tool, the skip decision ------------------------------------------------------


def _load_table(path: Optional[str]) -> List[Dict[str, Any]]:
    if path is None:
        return [dict(e) for e in TOOLS]
    data = json.loads(Path(path).read_text())
    return data["tools"] if isinstance(data, dict) else data


def _candidates(entry: Dict[str, Any]) -> List[str]:
    tool = entry["tool"]
    return [tool] if isinstance(tool, str) else list(tool)


def _label(entry: Dict[str, Any]) -> str:
    """The name a row goes by in the report and in --only: the flag, unless two rows share one flag."""
    return entry.get("label") or entry["flag"]


def _resolve_tool(tree: Path, entry: Dict[str, Any]) -> Optional[Path]:
    for rel in _candidates(entry):
        path = tree / rel
        if _is_file(path):  # an uncheckable path raises: the harness failed (exit 4), the tool is not 'missing'
            return path
    return None


_SQLITE_CLI = re.compile(r"(?:^|[;&|(`]|\$\(|\bexec\s|\bxargs\s)\s*sqlite3(?:\s|$)")


def _uses_sqlite_cli(text: str) -> bool:
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith("#"):
            continue
        if _SQLITE_CLI.search(stripped):
            return True
    return False


def _normalisers(entry: Dict[str, Any], field: str = "normalise") -> List[Dict[str, str]]:
    out = []
    for item in entry.get(field, []):
        if isinstance(item, str):
            spec = dict(NORMALISERS[item])
            spec["name"] = item
        else:
            spec = dict(item)
            spec.setdefault("name", "unnamed")
        out.append(spec)
    return out


def _apply_normalisers(text: str, specs: List[Dict[str, str]]) -> str:
    for spec in specs:
        text = re.sub(spec["pattern"], spec["replacement"], text, flags=re.MULTILINE)
    return text


def _basis(entry: Dict[str, Any], specs: List[Dict[str, str]]) -> str:
    parts = ["stdout+exit"] if entry.get("compare_stdout", True) else ["exit"]
    if entry.get("artifacts"):
        parts.append(f"artifacts[{len(entry['artifacts'])}]")
    text = "+".join(parts)
    if not entry.get("compare_stdout", True):
        text += f" (stdout excluded: {entry.get('stdout_excluded_why', 'by design')})"
    if specs:
        text += " (normalised: " + ", ".join(s["name"] for s in specs) + ")"
    return text


# --- scratch layout, snapshot, ids ---------------------------------------------------------------


class Scratch:
    """<root>/snapshot.db (the ONE snapshot), <root>/instr/sitecustomize.py, and the per-run tree
    <root>/run/{h,u,w}: h = ENGRAM_HOME, u = HOME, w = work. OFF and ON runs use the SAME paths, wiped
    between runs, so no path normalisation is ever needed."""

    def __init__(self, root: Path):
        self.root = root
        self.snapshot = root / "snapshot.db"
        self.instr = root / "instr"
        self.run = root / "run"
        self.home = self.run / "h"
        self.userhome = self.run / "u"
        self.work = self.run / "w"
        self.log = root / "opens.log"


def take_snapshot(live_db: Path, dest: Path) -> None:
    """The SQLite backup API, source opened read-only: a consistent copy, never a file copy of a live store."""
    try:
        src = sqlite3.connect(live_db.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error as exc:
        raise HarnessError(f"cannot open the live store read-only for the snapshot ({exc})") from exc
    try:
        dst = sqlite3.connect(str(dest))
        try:
            src.backup(dst)
        finally:
            dst.close()
    except sqlite3.Error as exc:
        raise HarnessError(f"the backup-API snapshot failed ({exc})") from exc
    finally:
        src.close()


def pick_ids(snapshot: Path) -> Dict[str, Any]:
    """Ids read from the SNAPSHOT (never the live store), the same for every OFF and ON run."""
    ids: Dict[str, Any] = {"node_id": "none", "person_name": "Nobody", "lesson_ids": []}
    try:
        conn = sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        return ids
    try:
        def first(sql: str):
            try:
                return conn.execute(sql).fetchone()
            except sqlite3.Error:
                return None
        row = (first("select id from nodes where is_current=1 and type like 'observation%' order by id limit 1")
               or first("select id from nodes where is_current=1 order by id limit 1"))
        if row:
            ids["node_id"] = row[0]
        row = first("select metadata from nodes where type='person' and is_current=1 order by id limit 1")
        if row and row[0]:
            try:
                name = json.loads(row[0]).get("name")
                if isinstance(name, str) and name:
                    ids["person_name"] = name
            except (ValueError, AttributeError):
                pass
        try:
            ids["lesson_ids"] = [r[0] for r in conn.execute(
                "select id from nodes where type='lesson' and is_current=1 order by id limit 3")]
        except sqlite3.Error:
            pass
    finally:
        conn.close()
    return ids


def _seed(names: List[str], sc: Scratch, ids: Dict[str, Any]) -> None:
    for name in names:
        if name == "ledger":
            # The ledger the reconcile tool reads; without ledgered lessons it never opens the store.
            lessons = ids["lesson_ids"] or ["ls_none"]
            lines = [json.dumps({"mode": "auto_demoted_lease", "lesson_id": lid}) for lid in lessons]
            (sc.home / "lesson-prevention-ledger.jsonl").write_text("\n".join(lines) + "\n")
        elif name == "transcripts":
            tdir = sc.work / "transcripts"
            tdir.mkdir(parents=True, exist_ok=True)
            calls = [{"message": {"content": [{"type": "tool_use", "name": "Bash", "input": {"command": cmd}}]}}
                     for cmd in ("ls -la", "python3 -m pytest -q", "cat notes.txt")]
            (tdir / "session-a.jsonl").write_text("\n".join(json.dumps(c) for c in calls) + "\n")
        else:
            raise HarnessError(f"unknown seed {name!r}")


def fresh_run(sc: Scratch, flag: str, flag_on: bool, entry: Dict[str, Any], ids: Dict[str, Any]) -> None:
    """Wipe the run tree and rebuild it from the ONE snapshot: store copy, a config carrying only this flag,
    the seeds. The open log is truncated, so each run's count is its own."""
    shutil.rmtree(sc.run, ignore_errors=True)
    for d in (sc.home, sc.userhome, sc.work, sc.work / "tmp"):
        d.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(sc.snapshot, sc.home / "knowledge.db")
    flags = {flag: bool(flag_on)}
    flags.update({other: bool(flag_on) for other in entry.get("also_on", [])})
    (sc.home / "config.json").write_text(json.dumps({"engramd": flags}))
    _seed(entry.get("seed", []), sc, ids)
    sc.log.write_text("")


# --- running a tool ------------------------------------------------------------------------------


def _mapping(sc: Scratch, tree: Path, python: str, ids: Dict[str, Any], live_db: Path) -> Dict[str, str]:
    return {
        "home": str(sc.home), "db": str(sc.home / "knowledge.db"), "work": str(sc.work), "tree": str(tree),
        "python": python, "node_id": str(ids["node_id"]), "person_name": json.dumps(ids["person_name"])[1:-1],
        "live_db": str(live_db),
    }


def _subst(text: str, mapping: Dict[str, str]) -> str:
    return Template(text).safe_substitute(mapping)


def _child_env(sc: Scratch, tree: Path, python: str, with_instrument: bool) -> Dict[str, str]:
    # A minimal environment: nothing of the seat's session leaks in (CLAUDE_PLUGIN_ROOT in particular would
    # point a tool at the live plugin). HOME is scratch, so a tool that writes under ~ writes there.
    env = {
        "PATH": os.environ.get("PATH", "/usr/bin:/bin"),
        "HOME": str(sc.userhome), "ENGRAM_HOME": str(sc.home), "TMPDIR": str(sc.work / "tmp"),
        "CLAUDE_PLUGIN_ROOT": str(tree), "PYTHON_BIN": python,
        "PYTHONDONTWRITEBYTECODE": "1", "LC_ALL": "C.UTF-8", "LANG": "C.UTF-8",
        # the embedding model is read from its cache, never downloaded
        "HF_HUB_OFFLINE": "1", "TRANSFORMERS_OFFLINE": "1",
    }
    hf_home = os.environ.get("HF_HOME") or str(Path.home() / ".cache" / "huggingface")
    if _is_dir(Path(hf_home)):
        env["HF_HOME"] = hf_home
    for key in ("SENTENCE_TRANSFORMERS_HOME", "TRANSFORMERS_CACHE", "HF_HUB_CACHE"):
        if os.environ.get(key):
            env[key] = os.environ[key]
    if with_instrument:
        env["PYTHONPATH"] = str(sc.instr)
        env["BATCHA_OPEN_LOG"] = str(sc.log)
        env["BATCHA_TARGET"] = _real(sc.home / "knowledge.db")
    return env


class RunResult:
    def __init__(self):
        self.exit: Optional[int] = None
        self.stdout = ""
        self.stderr = ""
        self.timed_out = False
        self.armed = 0
        self.opens = 0
        self.artifacts: Dict[str, str] = {}
        self.eval_error = ""  # set when the tool's outputs could not be evaluated after it ran


ABSENT = "<absent>"
EMPTY_DIR = "<empty-dir>"
EMPTY_FILE = "<empty-file>"


def _digest(path: Path) -> str:
    h = hashlib.sha256()
    h.update(path.read_bytes())
    return h.hexdigest()


def _digest_masked(path: Path, specs: List[Dict[str, str]]) -> str:
    """The digest of a file's text after the entry's named artifact normalisations (none: the raw bytes)."""
    if not specs:
        return _digest(path)
    text = _apply_normalisers(path.read_bytes().decode(errors="replace"), specs)
    return hashlib.sha256(text.encode()).hexdigest()


def _raise(exc: OSError) -> None:
    raise exc


def _files_under(root: Path) -> List[Path]:
    """Every regular file under a directory, sorted as `sorted(root.rglob("*"))` was. `rglob` skips a
    subdirectory it cannot list, so its files would vanish from the digest without a word; `os.walk` with an
    `onerror` that raises turns that into the OSError instead. Symlinked directories are not descended into
    (as with rglob); a symlink to a file is digested; a dangling one is skipped."""
    found = []
    for dirpath, _dirs, names in os.walk(root, onerror=_raise):
        for name in names:
            sub = Path(dirpath) / name
            if _is_file(sub):
                found.append(sub)
    return sorted(found)


def _artifact_digests(paths: List[str], specs: Optional[List[Dict[str, str]]] = None) -> Dict[str, str]:
    out: Dict[str, str] = {}
    specs = specs or []
    for text in paths:
        p = Path(text)
        st = _stat_or_absent(p)  # one stat decides: absent, a file, a directory; an uncheckable path raises
        if st is not None and stat.S_ISREG(st.st_mode):
            # a declared file of size 0 gives nothing to compare: counted as missing in judge(), like an empty dir
            out[text] = EMPTY_FILE if st.st_size == 0 else _digest_masked(p, specs)
        elif st is not None and stat.S_ISDIR(st.st_mode):
            files = _files_under(p)
            for sub in files:
                out[f"{text}::{sub.relative_to(p)}"] = _digest_masked(sub, specs)
            if not files:
                out[text] = EMPTY_DIR  # exists but holds nothing to compare: counted as missing in judge()
        else:
            out[text] = ABSENT
    return out


def run_tool(entry: Dict[str, Any], tool: Path, sc: Scratch, tree: Path, python: str, ids: Dict[str, Any],
             live_db: Path, timeout: float) -> RunResult:
    mapping = _mapping(sc, tree, python, ids, live_db)
    argv = [_subst(a, mapping) for a in entry.get("argv", [])]
    runner = entry.get("runner", "python")
    cmd = {"python": [python, str(tool)], "bash": ["bash", str(tool)], "exec": [str(tool)]}[runner] + argv
    stdin = _subst(entry["stdin"], mapping) if entry.get("stdin") is not None else ""
    env = _child_env(sc, tree, python, with_instrument=True)
    for k, v in entry.get("env", {}).items():
        env[k] = _subst(v, mapping)
    res = RunResult()
    proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                            cwd=str(sc.work), env=env, start_new_session=True)
    try:
        out, err = proc.communicate(stdin.encode(), timeout=timeout)
    except BaseException as exc:
        if not isinstance(exc, subprocess.TimeoutExpired):
            # a signal (SystemExit / KeyboardInterrupt) or a harness fault: do not leave the tool running
            # against a scratch directory that is about to be deleted
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            try:
                proc.wait(timeout=10)
            except Exception:
                pass
            raise
        res.timed_out = True
        try:  # the group this call started (start_new_session): its pid is its pgid
            os.killpg(proc.pid, signal.SIGKILL)
        except OSError:
            pass
        out, err = proc.communicate()
    res.exit = proc.returncode
    res.stdout = out.decode(errors="replace")
    res.stderr = err.decode(errors="replace")
    try:
        lines = sc.log.read_text().splitlines()
    except OSError:
        lines = []
    res.armed = sum(1 for ln in lines if ln.startswith("armed "))
    res.opens = sum(1 for ln in lines if ln.startswith("open "))
    try:
        res.artifacts = _artifact_digests([_subst(a, mapping) for a in entry.get("artifacts", [])],
                                          _normalisers(entry, "artifact_normalise"))
    except Exception as exc:  # this tool's outputs could not be read after it ran: its FAIL, not the run's
        res.eval_error = f"{type(exc).__name__}: {' '.join(str(exc).split())}"
    return res


# --- the scratch owner ---------------------------------------------------------------------------

_PING_PY = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "from pathlib import Path\n"
    "import engramd_client as ec\n"
    "r = ec.read('ping', {}, timeout=1.5, socket_path=ec.socket_path_for_home(Path(sys.argv[2])))\n"
    "sys.exit(0 if isinstance(r, ec.Ok) else 1)\n"
)


class ScratchOwner:
    """The tree's engramd_owner.py, detached in its own session, on the scratch ENGRAM_HOME."""

    def __init__(self, sc: Scratch, tree: Path, python: str, serve_timeout: float = 30.0):
        self.sc, self.tree, self.python, self.serve_timeout = sc, tree, python, serve_timeout
        self.proc: Optional[subprocess.Popen] = None
        self.reason = ""

    def start(self) -> bool:
        owner_py = self.tree / "engramd_owner.py"
        if not _is_file(owner_py):  # an uncheckable path raises (the harness failed); only an absent one is 'no file'
            self.reason = f"the tree has no engramd_owner.py ({owner_py})"
            return False
        env = _child_env(self.sc, self.tree, self.python, with_instrument=False)
        logf = open(self.sc.root / "owner.log", "ab")
        try:
            self.proc = subprocess.Popen([self.python, str(owner_py)], stdin=subprocess.DEVNULL, stdout=logf,
                                         stderr=logf, env=env, start_new_session=True, close_fds=True)
        except OSError as exc:
            self.reason = f"the owner could not be started ({exc})"
            return False
        finally:
            logf.close()
        deadline = time.monotonic() + self.serve_timeout
        while time.monotonic() < deadline:
            if self.proc.poll() is not None:
                self.reason = f"the owner exited with {self.proc.returncode}: {self._log_tail()}"
                return False
            try:
                ping = subprocess.run([self.python, "-c", _PING_PY, str(self.tree), str(self.sc.home)],
                                      env=env, capture_output=True, timeout=15)
                if ping.returncode == 0:
                    return True
            except subprocess.TimeoutExpired:
                pass
            time.sleep(0.3)
        self.reason = f"no ping answer within {self.serve_timeout:g}s: {self._log_tail()}"
        return False

    def _log_tail(self) -> str:
        try:
            return _tail((self.sc.root / "owner.log").read_text(errors="replace"), 400)
        except OSError:
            return "(no owner log)"

    def stop(self) -> None:
        proc, self.proc = self.proc, None
        if proc is None:
            return
        if proc.poll() is None:
            proc.terminate()
            try:
                proc.wait(timeout=10)
            except subprocess.TimeoutExpired:
                proc.kill()
                proc.wait(timeout=10)


# --- the verdict ---------------------------------------------------------------------------------


def _diff_note(a: str, b: str) -> str:
    diff = list(difflib.unified_diff(a.splitlines(), b.splitlines(), "OFF", "ON", lineterm="", n=0))
    return _tail(" | ".join(ln for ln in diff[2:8]), 300) or "(whitespace only)"


def judge(entry: Dict[str, Any], off: RunResult, on: RunResult, specs: List[Dict[str, str]]) -> Tuple[str, str]:
    """-> (verdict, reason): PASS, FAIL or CONTROL-SILENT. SKIPPED is decided before a tool runs."""
    ok_exits = entry.get("ok_exits", [0])
    for label, res in (("OFF", off), ("ON", on)):
        if res.eval_error:
            return "FAIL", f"the {label} run's outputs could not be evaluated ({res.eval_error})"
        if res.timed_out:
            return "FAIL", f"the {label} run timed out"
        if res.exit not in ok_exits:
            return "FAIL", f"the {label} run exited {res.exit} (expected {ok_exits})"
    for label, res in (("OFF", off), ("ON", on)):
        if res.armed == 0:
            return "FAIL", (f"opens not countable by the instrument: no Python process armed the open counter "
                            f"in the {label} run")
    problems: List[str] = []
    control_silent = False
    if entry.get("off_opens_required", True) and off.opens == 0:
        control_silent = True  # a verdict only if nothing below is a problem: every FAIL outranks it
    if entry.get("compare_stdout", True):
        a, b = _apply_normalisers(off.stdout, specs), _apply_normalisers(on.stdout, specs)
        if a != b:
            problems.append("OFF and ON stdout differ: " + _diff_note(a, b))
    if off.exit != on.exit:
        problems.append(f"exit codes differ (OFF {off.exit}, ON {on.exit})")
    for label, res in (("OFF", off), ("ON", on)):
        if entry.get("artifacts"):
            for key in sorted(res.artifacts):
                if res.artifacts[key] in (ABSENT, EMPTY_DIR, EMPTY_FILE):
                    kind = " (a zero-byte file)" if res.artifacts[key] == EMPTY_FILE else ""
                    problems.append(f"declared artifact {key} is missing in the {label} run{kind}")
    if off.artifacts != on.artifacts:
        bad = sorted(k for k in set(off.artifacts) | set(on.artifacts) if off.artifacts.get(k) != on.artifacts.get(k))
        problems.append("OFF and ON artifacts differ: " + ", ".join(bad[:4]))
    if on.opens > 0:
        problems.append(f"the ON run opened the store copy {on.opens} time(s) directly")
    if problems:
        return "FAIL", "; ".join(problems)
    if control_silent:
        return "CONTROL-SILENT", ("the OFF run made no direct open, so this run cannot show the counter would "
                                  "have seen one; check this tool by hand")
    return "PASS", f"outputs equal; ON run made 0 direct opens (OFF run: {off.opens})"


# --- one tool, end to end ------------------------------------------------------------------------


def evaluate(entry: Dict[str, Any], tree: Path, sc: Scratch, python: str, ids: Dict[str, Any], live_db: Path,
             timeout: float, owner_ready: Optional[Tuple[bool, str]], verbose: bool = False) -> Dict[str, Any]:
    flag = entry["flag"]
    specs = _normalisers(entry)
    result: Dict[str, Any] = {
        "flag": _label(entry), "tool": None, "verdict": "", "reason": "", "basis": _basis(entry, specs),
        "normalisations": [{"name": s["name"], "why": s.get("why", "")} for s in specs],
        "off_opens": None, "on_opens": None, "exit_off": None, "exit_on": None, "stderr_tail": "",
        "needs_owner": bool(entry.get("needs_owner", True)), "also_on": list(entry.get("also_on", [])),
    }
    tool = _resolve_tool(tree, entry)
    if tool is None:
        result.update(verdict="SKIPPED", reason=f"tool file not found in the tree: {', '.join(_candidates(entry))}")
        return result
    result["tool"] = str(tool.relative_to(tree))
    text = tool.read_text(errors="replace")
    if flag not in text:
        result.update(verdict="SKIPPED",
                      reason=f"the flag key {flag} does not appear in {result['tool']}: this tree predates the flag")
        return result
    if entry.get("runner", "python") != "python" and _uses_sqlite_cli(text):
        result.update(verdict="FAIL", reason="opens not countable by the instrument: the tool invokes the "
                                             "sqlite3 command-line binary, which the audit hook cannot see")
        return result
    if result["needs_owner"] and owner_ready is not None and not owner_ready[0]:
        result.update(verdict="FAIL", reason=f"scratch owner did not serve: {owner_ready[1]}")
        return result

    fresh_run(sc, flag, False, entry, ids)
    off = run_tool(entry, tool, sc, tree, python, ids, live_db, timeout)

    fresh_run(sc, flag, True, entry, ids)
    owner: Optional[ScratchOwner] = None
    try:
        if result["needs_owner"]:
            owner = ScratchOwner(sc, tree, python)
            if not owner.start():
                result.update(verdict="FAIL", reason=f"scratch owner did not serve: {owner.reason}",
                              off_opens=off.opens, exit_off=off.exit)
                return result
        on = run_tool(entry, tool, sc, tree, python, ids, live_db, timeout)
    finally:
        if owner is not None:
            owner.stop()

    verdict, reason = judge(entry, off, on, specs)
    result.update(verdict=verdict, reason=reason, off_opens=off.opens, on_opens=on.opens,
                  exit_off=off.exit, exit_on=on.exit)
    if verbose:
        result["stdout_head"], result["stderr_head"] = on.stdout[:200], on.stderr[:200]
    if verdict == "FAIL":
        failing = off if (off.exit not in entry.get("ok_exits", [0]) or off.timed_out) else on
        result["stderr_tail"] = _tail(failing.stderr)
    return result


# --- the C1 pre-flight ---------------------------------------------------------------------------


def _names_live_store(tokens: List[str], live_home_real: str, live_db_real: str) -> Optional[str]:
    for token in tokens:
        for piece in {token, token.split("=", 1)[-1]}:
            if not piece or "\n" in piece:
                continue
            candidate = _real(piece) if os.path.isabs(piece) else None
            if candidate and (candidate == live_db_real or _under(candidate, live_home_real)):
                return piece
    return None


STORE_SIBLINGS = ("", "-wal", "-shm", "-journal")


def _refuse_same_file_as_live(report: str, real: str, live_home: Path, live_db_real: str) -> None:
    """A hard link is another NAME for the same inode, so realpath cannot see it. An existing report file that
    shares (st_dev, st_ino) with the store, a -wal/-shm/-journal sibling, or any file at the top level of the
    live home is that file: writing the report would overwrite it. Raises Refused."""
    try:
        rst = os.stat(real)
    except OSError:
        return
    candidates = [live_db_real + s for s in STORE_SIBLINGS]
    try:
        candidates += [str(p) for p in live_home.iterdir()]
    except OSError:
        pass
    for cand in candidates:
        try:
            cst = os.stat(cand)
        except OSError:
            continue
        if (cst.st_dev, cst.st_ino) == (rst.st_dev, rst.st_ino):
            raise Refused(f"--report {report} is the same file as {cand} (a hard link: {rst.st_nlink} names for "
                          "one inode); a report must never overwrite a file of the live store or home")


REPORT_HINT = "use a path from `mktemp -d`"


def check_report_path(report: str, live_home: Path, base: Path, scratch_root: Optional[Path] = None) -> None:
    """The --report guard (below), with the usage hint appended to every refusal. Raises Refused."""
    try:
        _check_report_path(report, live_home, base, scratch_root)
    except Refused as exc:
        raise Refused(f"{exc}; {REPORT_HINT}") from None


def _check_report_path(report: str, live_home: Path, base: Path, scratch_root: Optional[Path] = None) -> None:
    """C1 for --report. The report is written after the tools have run, so a path that is (or leads to) the
    store would overwrite it. Resolved with realpath (a symlink to the store is the store), then compared by
    inode (a hard link to the store, a sibling or a top-level file of the live home is that file); a path whose
    parent directory does not exist is refused up front. Raises Refused."""
    real = _real(Path(report).expanduser())
    live_home_real = _real(live_home)
    live_db_real = _real(live_home / "knowledge.db")
    for suffix in STORE_SIBLINGS:
        if real == live_db_real + suffix:
            raise Refused(f"--report {report} is the live store ({live_db_real + suffix}); a report must never "
                          "overwrite it")
    if _under(real, live_home_real):
        raise Refused(f"--report {report} lies inside the live home {live_home_real}; write the report "
                      "somewhere else")
    if os.path.lexists(real) and not os.path.isfile(real):
        raise Refused(f"--report {report} is an existing path that is not a regular file")
    if scratch_root is not None:
        if _under(real, _real(scratch_root)):
            raise Refused(f"--report {report} lies inside this run's scratch directory, which the run deletes")
    else:
        base_real = _real(base)
        if _under(real, base_real) and os.path.relpath(real, base_real).split(os.sep)[0].startswith("bA-"):
            raise Refused(f"--report {report} lies inside a scratch directory under {base_real} of the kind "
                          "this run deletes")
    if os.path.isfile(real):
        _refuse_same_file_as_live(report, real, live_home, live_db_real)
    else:
        parent = os.path.dirname(real) or "."
        if not os.path.isdir(parent):
            raise Refused(f"--report {report}: its parent directory {parent} does not exist or cannot be "
                          "checked; create it first (the report is written after the tools ran)")


def preflight(live_home: Path, base: Path, table: List[Dict[str, Any]], tree: Path, python: str,
              report: Optional[str] = None) -> None:
    """Every C1 refusal that can be decided without creating anything. Raises Refused."""
    live_home_real = _real(live_home)
    live_db_real = _real(live_home / "knowledge.db")
    if report:
        check_report_path(report, live_home, base)
    if not _is_file(live_home / "knowledge.db"):  # an uncheckable store raises, naming the OSError
        raise HarnessError(f"no live store at {live_home / 'knowledge.db'}")
    base_real = _real(base)
    if _under(base_real, live_home_real):
        raise Refused(f"the scratch base {base_real} is inside the live home {live_home_real}; a scratch "
                      "directory must never be created in the seat's live home")
    # a throwaway mapping: the run paths are not made yet, so they stand in as unresolvable strings
    mapping = {"home": "<run-home>", "db": "<run-home>/knowledge.db", "work": "<run-work>", "tree": str(tree),
               "python": python, "node_id": "x", "person_name": "x", "live_db": str(live_home / "knowledge.db")}
    for entry in table:
        tokens = [_subst(a, mapping) for a in entry.get("argv", [])]
        tokens += [_subst(v, mapping) for v in entry.get("env", {}).values()]
        bad = _names_live_store(tokens, live_home_real, live_db_real)
        if bad:
            raise Refused(f"{entry['flag']}: an argument names the live store ({bad}); no tool ran")


def check_layout(sc: Scratch, live_home: Path, report: Optional[str] = None) -> None:
    if report:
        check_report_path(report, live_home, sc.root.parent, scratch_root=sc.root)
    live_home_real = _real(live_home)
    live_db_real = _real(live_home / "knowledge.db")
    for label, path in (("scratch root", sc.root), ("scratch ENGRAM_HOME", sc.home), ("scratch HOME", sc.userhome)):
        real = _real(path)
        if _overlap(real, live_home_real):
            raise Refused(f"the {label} {real} resolves into the live home {live_home_real}")
    if _real(sc.home / "knowledge.db") == live_db_real:
        raise Refused("the scratch store resolves to the live knowledge.db")


# --- the report ----------------------------------------------------------------------------------


def format_report(rep: Dict[str, Any]) -> str:
    lines = [
        "Batch A acceptance (part of #2652)",
        f"seat:          {rep['seat']}",
        f"sqlite:        {rep['sqlite_version']}   python: {rep['python']}",
        f"deployed tag:  {rep['deployed_tag']}",
        f"tree:          {rep['tree']}",
        "flags ON here: " + ("(unavailable: no engramd_owner_flags.py found)" if rep["flags_on"] is None
                             else (", ".join(rep["flags_on"]) or "(none)")),
        "",
    ]
    for t in rep["tools"]:
        opens = "" if t["on_opens"] is None else f"  opens(on={t['on_opens']} off={t['off_opens']})"
        tail = t["reason"] if t["verdict"] != "PASS" else ""
        also = f"  (also ON: {', '.join(t['also_on'])})" if t.get("also_on") else ""
        lines.append(f"{t['verdict']:<8} {t['flag']}  basis={t['basis']}{opens}{also}" + (f"  -- {tail}" if tail else ""))
        if t["verdict"] == "FAIL" and t["stderr_tail"]:
            lines.append("         stderr tail: " + t["stderr_tail"].replace("\n", " | ")[-400:])
    s = rep["summary"]
    lines += ["", f"summary: {s['PASS']} PASS, {s['FAIL']} FAIL, {s['CONTROL-SILENT']} CONTROL-SILENT, "
              f"{s['SKIPPED']} SKIPPED -> exit {rep['exit']}"]
    return "\n".join(lines)


def _home_forms() -> List[str]:
    """The operator's home as written (HOME) and as resolved, longest first; [] for no usable home."""
    home = os.path.expanduser("~")
    forms = {home.rstrip("/"), _real(Path(home)).rstrip("/")} if home and home != "~" else set()
    return sorted((f for f in forms if f), key=len, reverse=True)


def tilde_home(value: Any) -> Any:
    """Every string in `value` (a report dict, recursively) with the operator's home path written as `~`, so a
    report can be posted without the account name. A path outside the home stays absolute. Only a whole path
    component matches: a sibling folder whose name merely starts with the account name is not under it."""
    forms = _home_forms()
    if not forms:
        return value
    pattern = re.compile(r"(?<![\w.~/-])(?:" + "|".join(re.escape(f) for f in forms) + r")(?![\w.-])")

    def walk(v: Any) -> Any:
        if isinstance(v, str):
            return pattern.sub("~", v)
        if isinstance(v, list):
            return [walk(x) for x in v]
        if isinstance(v, dict):
            return {k: walk(x) for k, x in v.items()}
        return v

    return walk(value)


def write_report_atomically(report: str, text: str) -> None:
    """Write `text` to the --report path through a temp file in the SAME directory (one filesystem), fsync,
    then os.replace onto the path. A rename replaces the directory entry, so a hard link or symlink created
    after check_report_path leads nowhere: the store's inode is never opened for writing. The temp file is
    removed on any error. Raises OSError."""
    target = os.path.abspath(os.path.expanduser(report))
    fd, tmp = tempfile.mkstemp(dir=os.path.dirname(target), prefix=".bA-report-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        os.chmod(tmp, 0o644)  # mkstemp makes 0600; a plain write would have made 0666 & ~umask
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise


# --- main ----------------------------------------------------------------------------------------


_EXIT_EPILOG = """exit codes:
  0  every non-skipped tool PASS (and at least one ran)
  1  a tool FAILed (outranks CONTROL-SILENT)
  2  refused (C1, a --report path included) or bad input
  3  nothing was verified (every tool SKIPPED)
  4  the harness itself failed (snapshot, scratch setup, an OSError or other unexpected exception outside
     a tool run: one line, no traceback; a tool that crashes, or whose declared artifacts cannot be read
     after it ran, is a FAIL, not a 4)
  5  no FAIL, but at least one CONTROL-SILENT: not a PASS, check those tools by hand
  --stress (the #2652 stress test, slice 1) adds:
  6  NOT A PASS: a cell fell below its liveness floor (computed after the retry, so only a restarted owner
     that fails to answer the retries gets here); the oracle never ran
  7  BLIND: a kill whose window marker never appeared, a forced replay with no O6 comparison, a control (m1,
     S2/use_reward) not shown red by O1, or a campaign with no cells or without the control cell
  (under --stress 1 is red and 4 includes a client or owner that never answered in time: a hang is exit 4)
  SIGTERM / SIGINT run the cleanup (tool killed, scratch owner stopped, scratch removed), then exit 143 / 130.

stated limits (what a PASS does not cover):
  - stderr is never compared (it carries timing and paths); it is only shown, as a tail, for a FAIL.
  - the open counter arms per Python process: each tool runs with PYTHONPATH pointing at a scratch directory
    that holds a sitecustomize module. A Python child escapes it only when started with -I/-S (-I ignores
    PYTHONPATH, -S skips site and so sitecustomize) or with PYTHONPATH/the environment cleared; its opens
    are then not counted. Not found in the fifteen shipped tool files (store_read included) or their shell helpers (imported modules
    were not searched).
  - for the tools that write the store (regen_embeddings, backup) the resulting store state is not compared,
    only the output they print and the artifacts they declare."""


def _ignore_signals() -> Dict[int, Any]:
    """Ignore SIGTERM and SIGINT; -> the handlers they had (for _restore_signals). Not the main thread: no-op."""
    previous: Dict[int, Any] = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.signal(sig, signal.SIG_IGN)
        except ValueError:
            pass
    return previous


def _restore_signals(previous: Dict[int, Any]) -> None:
    for sig, handler in previous.items():
        signal.signal(sig, handler)


def _raise_on_signal(signum, _frame):
    """SIGTERM / SIGINT become SystemExit so every `finally` below runs (scratch owner, tool group, scratch dir).
    The first signal also switches both to ignored: a second one (a supervisor that retries `kill`) must not
    interrupt the cleanup that the first started."""
    _ignore_signals()
    raise SystemExit(128 + signum)


def main(argv: Optional[List[str]] = None) -> int:
    """Install the SIGTERM/SIGINT handlers for the run, restore the previous ones on the way out."""
    previous = {}
    for sig in (signal.SIGTERM, signal.SIGINT):
        try:
            previous[sig] = signal.signal(sig, _raise_on_signal)
        except ValueError:  # not the main thread: no handler can be installed, run without
            pass
    try:
        return _main(argv)
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


def _main(argv: Optional[List[str]]) -> int:
    p = argparse.ArgumentParser(prog=PROG, description=__doc__.split("\n\n")[0], epilog=_EXIT_EPILOG,
                                formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("--tree", help="the tree root under test (default: <live-home>/marketplace/plugins/engram)")
    p.add_argument("--live-home", help="the seat's ENGRAM_HOME (default: the shared resolver's value)")
    p.add_argument("--report", help="write the JSON report here (a path that is not in the live home or a scratch "
                                    "directory this run deletes: use a path from `mktemp -d`)")
    p.add_argument("--only", help="comma-separated flag keys to run (default: all)")
    p.add_argument("--python", default=sys.executable, help="the interpreter the tools run under")
    p.add_argument("--timeout", type=float, default=600.0, help="per-run limit in seconds (default 600)")
    p.add_argument("--scratch-base", help="where the scratch directory is created (default: the system temp dir)")
    p.add_argument("--keep-scratch", action="store_true", help="do not delete the scratch directory (a store copy)")
    p.add_argument("--table", help="TEST ONLY: a JSON table that replaces the shipped one")
    p.add_argument("--verbose", action="store_true",
                   help="add the first 200 characters of each tool's ON stdout and stderr to the report (the "
                        "output can carry node text from the store copy: leave it off for a shared report)")
    p.add_argument("--stress", action="store_true",
                   help="the #2652 owner write-path stress test, slice 1 (S1 and S2 on use_reward and "
                        "advance_moment_cursor, against a real scratch owner); uses --live-home, --tree, --report, "
                        "--python and --scratch-base as above, with the same C1 refusals")
    p.add_argument("--stress-run-file", help="--stress: where the run file (N, mix, seed, liveness floors, store "
                                             "source) is written before the run; held to the --report rule")
    p.add_argument("--stress-ops", help="--stress: comma-separated owner write ops to run (default: "
                                        + ",".join(STRESS_DEFAULT_OPS) + "); an op with no effect rule is refused")
    p.add_argument("--stress-scenarios", help="--stress: comma-separated scenarios (default: S1,S2)")
    p.add_argument("--stress-seed", type=int, default=STRESS_SEED, help="--stress: the workload seed")
    p.add_argument("--stress-suppress-retry", action="store_true", help=argparse.SUPPRESS)    # TEST ONLY
    p.add_argument("--stress-inject-override", help=argparse.SUPPRESS)                        # TEST ONLY
    p.add_argument("--stress-marker-wait", type=float, help=argparse.SUPPRESS)                # TEST ONLY
    p.add_argument("--stress-client", help=argparse.SUPPRESS)                                 # internal: one client
    args = p.parse_args(argv)
    if args.stress_client:
        return _stress_client_main(args.stress_client)

    try:
        live_home = Path(args.live_home).expanduser() if args.live_home else _load_owner_read().engram_home()
    except ValueError as exc:
        print(f"{PROG}: error -- {' '.join(str(exc).split())}", file=sys.stderr)
        return EXIT_REFUSED
    if not live_home.is_absolute():
        print(f"{PROG}: error -- --live-home must be an absolute path, got {str(live_home)!r}", file=sys.stderr)
        return EXIT_REFUSED
    tree = Path(args.tree).expanduser() if args.tree else live_home / "marketplace" / "plugins" / "engram"
    python = args.python
    if args.stress:
        return _run_stress(args, live_home, tree, python,
                           Path(args.scratch_base).expanduser() if args.scratch_base else Path(tempfile.gettempdir()))
    try:
        table = _load_table(args.table)
    except (OSError, ValueError, KeyError) as exc:
        print(f"{PROG}: error -- cannot read the table ({exc})", file=sys.stderr)
        return EXIT_REFUSED
    if args.only:
        wanted = {f.strip() for f in args.only.split(",") if f.strip()}
        unknown = wanted - {_label(e) for e in table}
        if unknown:
            print(f"{PROG}: error -- --only names flags that are not in the table: {sorted(unknown)}", file=sys.stderr)
            return EXIT_REFUSED
        table = [e for e in table if _label(e) in wanted]
    base = Path(args.scratch_base).expanduser() if args.scratch_base else Path(tempfile.gettempdir())

    sc: Optional[Scratch] = None
    try:
        preflight(live_home, base, table, tree, python, args.report)
        base.mkdir(parents=True, exist_ok=True)
        sc = Scratch(Path(tempfile.mkdtemp(prefix="bA-", dir=str(base))))
        check_layout(sc, live_home, args.report)
        sc.instr.mkdir()
        (sc.instr / "sitecustomize.py").write_text(INSTRUMENT_SRC)
        take_snapshot(live_home / "knowledge.db", sc.snapshot)
        ids = pick_ids(sc.snapshot)

        # a tool that needs the owner is only run once a scratch owner has been seen to serve
        owner_ready: Optional[Tuple[bool, str]] = None
        if any(e.get("needs_owner", True) and _resolve_tool(tree, e) is not None for e in table):
            fresh_run(sc, "owner_probe", True, {}, ids)
            probe = ScratchOwner(sc, tree, python)
            try:
                owner_ready = (probe.start(), probe.reason)
            finally:
                probe.stop()

        results = [evaluate(e, tree, sc, python, ids, live_home / "knowledge.db", args.timeout, owner_ready,
                            args.verbose)
                   for e in table]
    except Refused as exc:
        print(f"{PROG}: refused -- {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except HarnessError as exc:
        print(f"{PROG}: error -- {exc}", file=sys.stderr)
        return EXIT_HARNESS
    except Exception as exc:  # OSError and anything else unexpected OUTSIDE a tool run: the harness failed
        print(f"{PROG}: error -- harness failure ({type(exc).__name__}: {' '.join(str(exc).split())})",
              file=sys.stderr)
        return EXIT_HARNESS
    finally:
        # no signal may cut the cleanup short; the handlers come back when it is done
        held = _ignore_signals()
        try:
            if sc is not None and not args.keep_scratch:
                shutil.rmtree(sc.root, ignore_errors=True)
        finally:
            _restore_signals(held)

    summary = {k: sum(1 for r in results if r["verdict"] == k) for k in ("PASS", "FAIL", "CONTROL-SILENT", "SKIPPED")}
    if summary["FAIL"]:
        code = EXIT_FAIL
    elif summary["CONTROL-SILENT"]:
        code = EXIT_CONTROL_SILENT
    elif summary["PASS"] == 0:
        code = EXIT_NOTHING
    else:
        code = EXIT_PASS
    report = {
        "seat": socket.gethostname(), "sqlite_version": _sqlite_version(python), "python": sys.version.split()[0],
        "deployed_tag": _deployed_tag(live_home), "tree": str(tree), "flags_on": _flags_on(live_home, tree),
        "tools": results, "summary": summary, "exit": code,
    }
    report = tilde_home(report)
    print(format_report(report))
    if args.report:
        try:
            write_report_atomically(args.report, json.dumps(report, indent=2) + "\n")
        except OSError as exc:
            print(f"{PROG}: error -- cannot write the report ({exc})", file=sys.stderr)
            return EXIT_HARNESS
    return code


# =====================================================================================================
# STRESS MODE (`--stress`): the #2652 owner write-path stress test, slice 1 (job B)
# =====================================================================================================
#
# Design: engram#2652, comment 7638488361 (Borges v1) and Zephyr's A1-A6 (comment 7638513560). This is slice 1
# and only slice 1: scenarios S1 (owner SIGKILL before COMMIT) and S2 (SIGKILL after COMMIT, before the reply),
# on the two owner writes that have an effect rule (`use_reward`, `advance_moment_cursor`), with N=4 client
# processes against one REAL owner, on a scratch copy of a backup-API snapshot. m1 is today's code: S2 on
# `use_reward` is the CONTROL and O1 MUST be red there (the in-memory dedupe dies with the process).
#
# Not in slice 1, and not stubbed as passing: S0, S3-S8, the phase-2 tool paths, O2, m2, m3.
#
# What a verdict means. Exactly four: PASS, red, BLIND, NOT A PASS.
#   BLIND       the instrument could not see: a kill scenario whose window-open marker never appeared (the kill
#               did not land where the scenario says), a forced replay (S2) that produced no O6 comparison, or a
#               control (m1) that stayed green.
#   NOT A PASS  below the scenario's liveness floor (minimum acked fraction, written in the run file BEFORE the
#               run): the oracle never got to run. Not red, not PASS.
#   red         an oracle (O1, O4, O5, O6, or the scenario's own expectation) fired.
#   PASS        none of the above.
# Precedence when several hold: marker-missing BLIND, zero-O6 BLIND, NOT A PASS, control-stayed-green BLIND,
# red, PASS (see `decide_verdict`).

EXIT_STRESS_NOT_A_PASS, EXIT_STRESS_BLIND = 6, 7
STRESS_VERDICTS = ("PASS", "red", "BLIND", "NOT A PASS")
REPLY_CLASSES = ("ok", "replayed", "rejected", "unavailable", "indeterminate", "timeout")
STRESS_SCENARIOS = ("S1", "S2")
STRESS_DEFAULT_OPS = ("use_reward", "advance_moment_cursor")
STRESS_N = 4                 # client processes (slice 1: fixed small N, written in the run file)
STRESS_CALLS = 2             # calls per client
STRESS_SEED = 20261212       # fixed seed, written in the run file
STRESS_DELAY_S = 0.5         # the injected delay: under the 2.0 s client write deadline, so the victim still waits
STRESS_FLOORS = {"S1": 0.75, "S2": 0.75}   # minimum acked fraction, per scenario
STRESS_MARKER_WAIT_S = 20.0
STRESS_PHASE_WAIT_S = 90.0
ALPHA_MENTION = 0.10         # USE_ALPHA["mention"]: the Q-update the O1 rule inverts (copied, not imported)
# The window each kill scenario waits for: (scenario, method) -> (module:attr target, marker ordinal to kill at).
# S1 lands inside the op's execute step, before COMMIT. S2 lands on a call that runs only AFTER the commit:
# `_moment_cursor_readback` (called only on an applied advance) and the SECOND `_use_reward_read_rows` of a
# write (the first is the pre-commit "expected" read, the second the post-commit read-back).
STRESS_WINDOWS: Dict[Tuple[str, str], Tuple[str, int]] = {
    ("S1", "use_reward"): ("engramd_owner:er.use_reward", 1),
    ("S1", "advance_moment_cursor"): ("engramd_owner:emc.advance_moment_cursor", 1),
    ("S2", "use_reward"): ("engramd_owner:EngramdOwner._use_reward_read_rows", 2),
    ("S2", "advance_moment_cursor"): ("engramd_owner:EngramdOwner._moment_cursor_readback", 1),
}
STRESS_CONTROLS = {("S2", "use_reward")}   # m1: today's code; O1 must be red here
M1_DEDUPE_NEEDLE = 'self._use_reward_seen: "OrderedDict[str, dict]" = OrderedDict()'

STRESS_EFFECT_RULES: Dict[str, str] = {
    "use_reward": "node utility_score moves by exactly one Q-update (alpha 0.10) per acked request_id; an unacked "
                  "request_id moved it zero or one time",
    "advance_moment_cursor": "metadata.special_moment_cursor advances by exactly one per resolved call of a "
                             "compare-and-set chain; an unresolved call advanced it zero or one time",
}


class NoEffectRule(Refused):
    """An op the run asked for has no effect rule (C-e): refused before the run starts."""


class MutantNotApplied(Exception):
    """The text a mutant claims to run is not the text present (A6): nothing was applied."""


def _canon(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def params_digest(params: Any) -> str:
    return hashlib.sha256(_canon(params).encode("ascii")).hexdigest()


# --- the effect table (C-e) ----------------------------------------------------------------------


def effect_rules() -> Dict[str, str]:
    return dict(STRESS_EFFECT_RULES)


def uncovered_write_methods(write_methods) -> List[str]:
    """The owner write methods that have no effect rule yet (slice 1 covers two)."""
    return sorted(set(write_methods) - set(STRESS_EFFECT_RULES))


def require_effect_rules(ops, write_methods) -> None:
    """C-e. Every op a run asks for must be an owner write method AND have an effect rule; otherwise refuse,
    naming each, before anything starts."""
    wm = set(write_methods)
    unknown = sorted(o for o in ops if o not in wm)
    unruled = sorted(o for o in ops if o in wm and o not in STRESS_EFFECT_RULES)
    problems = []
    if unknown:
        problems.append("not an owner write method of this tree: " + ", ".join(unknown))
    if unruled:
        problems.append("no effect rule: " + ", ".join(unruled))
    if problems:
        raise NoEffectRule("; ".join(problems) + "; slice 1 has rules for " + ", ".join(sorted(STRESS_EFFECT_RULES))
                           + " only, and an op without a rule cannot be judged (the run did not start)")


def load_write_methods(tree: Path, python: str) -> frozenset:
    """The owner's own WRITE_METHODS, read by importing the tree's engramd_owner.py in a child process (the
    effect table is generated from it, never typed here)."""
    code = ("import sys, json\nsys.path.insert(0, sys.argv[1])\nimport engramd_owner as eo\n"
            "print(json.dumps(sorted(eo.WRITE_METHODS)))\n")
    scratch = tempfile.mkdtemp(prefix="bA-wm-")
    try:
        env = {"PATH": os.environ.get("PATH", "/usr/bin:/bin"), "ENGRAM_HOME": scratch, "HOME": scratch,
               "PYTHONDONTWRITEBYTECODE": "1"}
        proc = subprocess.run([python, "-c", code, str(tree)], capture_output=True, text=True, timeout=120,
                              env=env, cwd=scratch)
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise HarnessError(f"cannot read WRITE_METHODS from {tree} ({type(exc).__name__}: {exc})") from exc
    finally:
        shutil.rmtree(scratch, ignore_errors=True)
    if proc.returncode != 0:
        raise HarnessError(f"cannot read WRITE_METHODS from {tree}: {_tail(proc.stderr, 300)}")
    try:
        return frozenset(json.loads(proc.stdout.strip().splitlines()[-1]))
    except (ValueError, IndexError) as exc:
        raise HarnessError(f"cannot read WRITE_METHODS from {tree}: unparseable output ({exc})") from exc


# --- the ack log (C-f) ---------------------------------------------------------------------------

_ack_fsync = os.fsync  # a seam: tests spy on it


def _ack_after_reply_hook(entry: Dict[str, Any]) -> None:
    """Called with the reply in hand and the line NOT yet written. A seam: a test kills the client here to prove
    that the shortfall is reported under `lost`."""


def classify_reply(method: str, result: Any, retry: bool = False) -> Tuple[str, Dict[str, Any]]:
    """An engramd_client result -> (reply class, fields). Classes: ok, replayed, rejected, unavailable,
    indeterminate, timeout.

    `replayed`: a use_reward Ok with duplicate True; and, for advance_moment_cursor, the compare-and-set's
    `applied: False, reason: stale` answer to a RETRY of the same from_cursor (the owner returns status ok: a typed
    answer, not a refusal). The same stale answer to a first attempt is `ok` with applied False, never `rejected`.
    A mid-flight owner death (Unavailable `protocol`) and a committed-but-unverified refusal are `indeterminate`:
    the write may have committed."""
    kind = type(result).__name__
    if kind == "Ok":
        res = result.result
        fields = {"result": res}
        if isinstance(res, dict):
            if method == "use_reward" and res.get("duplicate") is True:
                return "replayed", fields
            if (method == "advance_moment_cursor" and retry and res.get("applied") is False
                    and res.get("reason") == "stale"):
                return "replayed", fields
        return "ok", fields
    if kind == "Rejected":
        commit = getattr(result, "commit", None)
        fields = {"reason": result.reason, "commit": commit}
        if commit in ("committed_unverified", "indeterminate"):
            return "indeterminate", fields
        return "rejected", fields
    if kind == "Unavailable":
        reason = getattr(result, "reason", None)
        fields = {"reason": reason}
        if reason == "timeout":
            return "timeout", fields
        if reason == "protocol":
            return "indeterminate", fields
        return "unavailable", fields
    raise TypeError(f"unrecognised owner reply type {kind!r}")


class AckLog:
    """One client's JSONL ack log. `append` writes the line and fsyncs it before it returns."""

    def __init__(self, path):
        self.path = str(path)
        self._fd = os.open(self.path, os.O_WRONLY | os.O_APPEND | os.O_CREAT, 0o600)

    def append(self, entry: Dict[str, Any]) -> None:
        data = (json.dumps(entry, sort_keys=True) + "\n").encode()
        while data:
            written = os.write(self._fd, data)
            data = data[written:]
        _ack_fsync(self._fd)

    def close(self) -> None:
        try:
            os.close(self._fd)
        except OSError:
            pass


def call_with_ack(log: AckLog, *, client: str, seq: int, call_id: str, attempt: int, method: str, params: Any,
                  request_id: Optional[str], send, act=None, retry: bool = False):
    """Make ONE call and log it. Order is the contract: send -> reply -> the line is written AND fsynced -> only
    then does the client act on the reply (`act`). Every call writes a line, failures included; lines are tagged
    by class, never filtered. -> (reply, entry)."""
    t_send = time.time()
    reply = send()
    t_reply = time.time()
    cls, fields = classify_reply(method, reply, retry=retry)
    rid = request_id if request_id is not None else getattr(reply, "request_id", None)
    entry = {"client": client, "seq": seq, "call_id": call_id, "attempt": attempt, "method": method,
             "request_id": rid, "params_digest": params_digest(params), "class": cls, "fields": fields,
             "t_send": t_send, "t_reply": t_reply}
    _ack_after_reply_hook(entry)
    log.append(entry)
    if act is not None:
        act(reply)
    return reply, entry


def read_ack_lines(path) -> List[Dict[str, Any]]:
    """The lines of an ack log; a torn last line (a client killed mid-write) is not a line."""
    out: List[Dict[str, Any]] = []
    try:
        text = Path(path).read_text(errors="replace")
    except OSError:
        return out
    for raw in text.splitlines():
        try:
            row = json.loads(raw)
        except ValueError:
            continue
        if isinstance(row, dict):
            out.append(row)
    return out


def lost_report(planned: Dict[str, int], paths: Dict[str, Any], attempt: int = 1) -> Dict[str, int]:
    """A5. The parent knows how many calls it launched per client; the shortfall against that client's line count
    (lines of this attempt) is `lost`: a client killed between its reply and its fsync leaves no line."""
    out = {}
    for client, n in planned.items():
        lines = [r for r in read_ack_lines(paths[client]) if r.get("attempt", 1) == attempt]
        out[client] = max(0, int(n) - len(lines))
    return out


# --- a hook-style client's outcome comes from OUTSIDE the call (C-d) ---------------------------------


def run_hook_client(cmd: List[str], *, call_id: str, log_path, stdin_text: str = "", timeout: float = 30.0,
                    env: Optional[Dict[str, str]] = None) -> Dict[str, Any]:
    """Run a hook as a process, with its JSON payload on stdin. The START STAMP is written (and fsynced) before the
    hook launches; the OUTCOME line (exit code, signal, duration) is written after the hook is reaped. The hook's
    own output is never the evidence of what happened: a killed hook and a hook that found nothing look the same
    on the wire (empty stdout, exit 0 on the lesson-tripwire hook)."""
    log = AckLog(log_path)
    try:
        log.append({"kind": "start", "call_id": call_id, "t": time.time(), "cmd": [str(c) for c in cmd][:2]})
        started = time.monotonic()
        timed_out = False
        proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                                env=env, start_new_session=True)
        try:
            out, _err = proc.communicate(stdin_text.encode(), timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
            try:
                os.killpg(proc.pid, signal.SIGKILL)
            except OSError:
                pass
            out, _err = proc.communicate()
        rc = proc.returncode
        outcome = "timeout" if timed_out else ("signaled" if rc is not None and rc < 0 else "exited")
        entry = {"kind": "outcome", "call_id": call_id, "outcome": outcome,
                 "exit": rc if (rc is not None and rc >= 0) else None,
                 "signal": -rc if (rc is not None and rc < 0) else None,
                 "duration_s": round(time.monotonic() - started, 4), "stdout_bytes": len(out)}
        log.append(entry)
        return {k: v for k, v in entry.items() if k != "kind"}
    finally:
        log.close()


def hook_outcomes(log_path) -> Dict[str, Dict[str, Any]]:
    """call_id -> outcome. A start stamp with no outcome line is `killed` (the hook or its wrapper died before it
    could be reaped), never "found nothing"."""
    starts: Dict[str, Dict[str, Any]] = {}
    outcomes: Dict[str, Dict[str, Any]] = {}
    for row in read_ack_lines(log_path):
        if row.get("kind") == "start":
            starts[row["call_id"]] = row
        elif row.get("kind") == "outcome":
            outcomes[row["call_id"]] = {k: v for k, v in row.items() if k != "kind"}
    result = dict(outcomes)
    for call_id in starts:
        if call_id not in outcomes:
            result[call_id] = {"call_id": call_id, "outcome": "killed",
                               "detail": "start stamp with no outcome line: killed before it could be reaped"}
    return result


# --- the verdict --------------------------------------------------------------------------------


def decide_verdict(*, marker_seen: bool, kill_scenario: bool, forced_replay: bool, o6_comparisons: int,
                   acked_fraction: float, floor: float, control: bool, reds: List[str]) -> Tuple[str, str]:
    """One cell's verdict, one of STRESS_VERDICTS, with the reason. Precedence: a kill that never landed (BLIND),
    a forced replay with no O6 comparison (BLIND), below the liveness floor (NOT A PASS: the oracle never got to
    run, so a red read from such a run is not a finding either), a control that stayed green (BLIND), red, PASS."""
    if kill_scenario and not marker_seen:
        return "BLIND", "the window-open marker never appeared: the kill did not land where the scenario says"
    if forced_replay and o6_comparisons == 0:
        return "BLIND", "a forced replay produced zero O6 comparisons"
    if acked_fraction < floor:
        return "NOT A PASS", (f"acked fraction {acked_fraction:.2f} is below the liveness floor {floor:.2f}: "
                              "the oracle never got to run")
    if control:
        if any(r.startswith("O1") for r in reds):
            return "red", "control fired: " + "; ".join(reds[:3])
        if reds:
            return "BLIND", ("the control was red, but not by O1 (" + "; ".join(reds[:2]) + "): O1 is the oracle "
                             "that must see m1, so it did not fire")
        return "BLIND", "the control stayed green: O1 must be red on today's code (m1), so the oracle is blind here"
    if reds:
        return "red", "; ".join(reds[:3])
    return "PASS", ""


def write_run_file(path, *, seed: int, n: int, calls_per_client: int, scenarios: List[str],
                   floors: Dict[str, float], delay_s: float, ops: List[str], store_source: str,
                   marker_wait_s: float = STRESS_MARKER_WAIT_S, extra: Optional[Dict[str, Any]] = None) -> Path:
    """The run file: N, the mix, the seed, the per-scenario liveness floors and the store source, written (and
    fsynced) BEFORE any traffic. The verdict reads the floors back from this file. A scenario with no floor is
    refused: a floor chosen after the run is no floor."""
    missing = [s for s in scenarios if s not in floors]
    if missing:
        raise Refused(f"no liveness floor written for scenario(s) {', '.join(missing)}; the floor is written "
                      "before the run or the run does not start")
    body = {"slice": 1, "seed": seed, "n": n, "calls_per_client": calls_per_client, "scenarios": list(scenarios),
            "ops": list(ops), "mix": {op: 1 for op in ops}, "floors": {s: floors[s] for s in scenarios},
            "delay_s": delay_s, "marker_wait_s": marker_wait_s, "store_source": store_source,
            "written_at": time.time()}
    if extra:
        body.update(extra)
    p = Path(path)
    fd = os.open(str(p), os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o644)
    try:
        os.write(fd, (json.dumps(body, indent=2, sort_keys=True) + "\n").encode())
        os.fsync(fd)
    finally:
        os.close(fd)
    return p


def read_floor(path, scenario: str) -> float:
    return float(json.loads(Path(path).read_text())["floors"][scenario])


# --- mutants and m1 (C-g, A6) -------------------------------------------------------------------


def assert_text_present(path, needle: str, label: str) -> None:
    """The text a mutant (or m1) claims to run must be the text present in the file."""
    try:
        text = Path(path).read_text(errors="replace")
    except OSError as exc:
        raise MutantNotApplied(f"{label}: cannot read {path} ({exc})") from exc
    if needle not in text:
        raise MutantNotApplied(f"{label}: the expected text is not present in {path}: {needle!r}; "
                               "nothing was applied")


def m1_premise_check(tree: Path) -> None:
    """m1 is today's code, not a hand edit. Its premise is that `use_reward` still holds its dedupe in memory (dies
    with the process). When that text goes away (S-4.0 landed), the control is no longer today's code: the harness
    stops and says so, rather than running a different owner under the name m1. Limit: this is a text check on the
    dedupe's declaration; a persistent layer ADDED beside the in-memory one is seen only by S2 itself."""
    owner = Path(tree) / "engramd_owner.py"
    try:
        assert_text_present(owner, M1_DEDUPE_NEEDLE, "m1")
    except MutantNotApplied as exc:
        raise HarnessError(f"m1 premise gone: the tree's use_reward no longer holds its dedupe in-memory "
                           f"({exc}); the S2/use_reward control is no longer today's code: re-baseline the "
                           "campaign (S-4.0?)") from exc


def build_mutant_tree(repo, dest, edits, label: str = "mutant") -> Path:
    """A6. A mutant runs from a scratch `--shared` clone of `repo` (never the deployed tree), with each
    (relative path, old text, new text) edit applied, and the harness asserts the mutated text is present. An
    edit whose old text is not found exactly once raises MutantNotApplied."""
    dest = Path(dest)
    try:
        subprocess.run(["git", "clone", "--shared", "--quiet", str(repo), str(dest)], check=True,
                       capture_output=True, text=True, timeout=300)
    except (OSError, subprocess.SubprocessError) as exc:
        raise HarnessError(f"{label}: cannot make a shared clone of {repo} ({exc})") from exc
    try:
        for rel, old, new in edits:
            target = dest / rel
            text = target.read_text()
            if old == new or text.count(old) != 1:
                raise MutantNotApplied(f"{label}: the old text occurs {text.count(old)} time(s) in {rel} "
                                       "(need exactly 1, and a different new text); nothing was applied")
            target.write_text(text.replace(old, new))
            assert_text_present(target, new, label)
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


def flag_identical_failures(signatures: Dict[str, str]) -> List[str]:
    """A6. Two mutants with identical failure output count as 'nothing was applied': every mutant sharing a
    signature is flagged."""
    by_sig: Dict[str, List[str]] = {}
    for name, sig in signatures.items():
        by_sig.setdefault(sig, []).append(name)
    return sorted(n for names in by_sig.values() if len(names) > 1 for n in names)


# --- the oracle ---------------------------------------------------------------------------------


def _qstep(u: float) -> float:
    return round(u + ALPHA_MENTION * (1.0 - u), 6)


def _touch_count(u0: Optional[float], u1: Optional[float], limit: int = 64) -> Optional[int]:
    """How many Q-updates take `u0` to `u1` (None when no number does)."""
    a = 0.0 if u0 is None else float(u0)
    b = 0.0 if u1 is None else float(u1)
    if a == b:
        return 0
    cur = a
    for k in range(1, limit + 1):
        cur = _qstep(cur)
        if cur == b:
            return k
    return None


def oracle_use_reward(before: Dict[str, Any], after: Dict[str, Any], calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """O1 / O5 for use_reward. `calls`: {call_id, node_ids, acked}. O1: every acked call moved its node(s)
    exactly once; an unacked one moved them zero or one time (O3), never two. O5: touch counts over the WHOLE
    table equal the acked touches (plus at most the unacked ones): a node nobody asked to touch that moved is red.
    The Q-update is inverted with the table's own alpha, outside the owner."""
    touches: Dict[str, Optional[int]] = {}
    for nid in set(before) | set(after):
        if before.get(nid) != after.get(nid):
            touches[nid] = _touch_count(before.get(nid), after.get(nid))
    on_node: Dict[str, Dict[str, List[str]]] = {}
    for c in calls:
        for nid in c["node_ids"]:
            slot = on_node.setdefault(nid, {"acked": [], "unacked": []})
            slot["acked" if c["acked"] else "unacked"].append(c["call_id"])
    o1: List[str] = []
    o5: List[str] = []
    present_unacked = 0
    for nid, slot in sorted(on_node.items()):
        k = touches.get(nid, 0)
        lo, hi = len(slot["acked"]), len(slot["acked"]) + len(slot["unacked"])
        if k is None:
            o1.append(f"node {nid}: utility {before.get(nid)} -> {after.get(nid)} is not a whole number of "
                      f"Q-updates (acked call(s) {slot['acked']})")
        elif k < lo or k > hi:
            o1.append(f"node {nid}: touched {k} time(s); acked call(s) {slot['acked']} and unacked "
                      f"{slot['unacked']} allow {lo}..{hi}")
        elif slot["unacked"]:
            present_unacked += max(0, min(k - lo, len(slot["unacked"])))
    for nid, k in sorted(touches.items()):
        if nid not in on_node:
            o5.append(f"node {nid} outside the plan moved ({before.get(nid)} -> {after.get(nid)})")
    total = sum(k for k in touches.values() if k)
    acked_touches = sum(len(c["node_ids"]) for c in calls if c["acked"])
    unacked_touches = sum(len(c["node_ids"]) for c in calls if not c["acked"])
    if not acked_touches <= total <= acked_touches + unacked_touches and not o5:
        o5.append(f"total touches {total}; acked touches {acked_touches} (+ up to {unacked_touches} unacked)")
    return {"o1": o1, "o5": o5, "touches": {k: v for k, v in touches.items() if k in on_node},
            "touches_total": total, "present_unacked": present_unacked}


def oracle_cursor(before: Dict[str, int], after: Dict[str, int], calls: List[Dict[str, Any]]) -> Dict[str, Any]:
    """O1 / O5 for advance_moment_cursor. `calls`: {call_id, person_id, from_cursor, resolved}. Each person's
    cursor ends between start + resolved calls and that + the unresolved ones; a person outside the plan that
    moved is red."""
    by_person: Dict[str, List[Dict[str, Any]]] = {}
    for c in calls:
        by_person.setdefault(c["person_id"], []).append(c)
    o1: List[str] = []
    o5: List[str] = []
    present_unacked = 0
    for pid, cs in sorted(by_person.items()):
        c0 = before.get(pid, 0)
        final = after.get(pid, c0)
        resolved = sum(1 for c in cs if c["resolved"])
        unresolved = len(cs) - resolved
        lo, hi = c0 + resolved, c0 + len(cs)
        if not lo <= final <= hi:
            o1.append(f"person {pid}: cursor {c0} -> {final}; {resolved} resolved and {unresolved} unresolved "
                      f"call(s) allow {lo}..{hi}")
        else:
            present_unacked += max(0, min(final - lo, unresolved))
    for pid in sorted(set(before) | set(after)):
        if pid not in by_person and before.get(pid, 0) != after.get(pid, 0):
            o5.append(f"person {pid} outside the plan moved ({before.get(pid, 0)} -> {after.get(pid, 0)})")
    total = sum(after.get(p, before.get(p, 0)) - before.get(p, 0) for p in by_person)
    return {"o1": o1, "o5": o5, "touches_total": total, "present_unacked": present_unacked}


def o6_compare(method: str, original: Dict[str, Any], replay: Dict[str, Any]) -> Dict[str, Any]:
    """O6: a replayed ack against the original. use_reward: byte-equal canonical JSON once the `duplicate` flag
    (True on a replay by design) is normalised. advance_moment_cursor: the compare-and-set answers a replay
    with `applied: False, reason: stale` and the cursor, which can never be byte-equal to the original's
    `applied: True`, so what must agree is the cursor both name."""
    if method == "advance_moment_cursor":
        eq = original.get("cursor") == replay.get("cursor")
        return {"kind": "cursor", "equal": eq,
                "detail": None if eq else {"original": original.get("cursor"), "replay": replay.get("cursor")}}
    a, b = json.loads(_canon(original)), json.loads(_canon(replay))
    for doc in (a, b):
        if isinstance(doc.get("result"), dict) and "duplicate" in doc["result"]:
            doc["result"]["duplicate"] = False
    ca, cb = _canon(a), _canon(b)
    return {"kind": "bytes", "equal": ca == cb, "detail": None if ca == cb else {"original": ca, "replay": cb}}


# --- readings (O4 and the state the oracles read) -----------------------------------------------

_EB_CACHE: Dict[str, Any] = {}


def _load_engram_backup(tree: Path):
    """engram_backup from the tree under test (`_fts_row_predicates` and `check_fts_integrity` live there, and the
    indexable-node rule is never re-expressed here)."""
    key = str(tree)
    if key not in _EB_CACHE:
        path = Path(tree) / "engram_backup.py"
        if str(tree) not in sys.path:
            sys.path.append(str(tree))  # appended, never inserted (#2565): its sibling imports resolve from here
        spec = importlib.util.spec_from_file_location("engram_backup_stress_tree", path)
        mod = importlib.util.module_from_spec(spec)
        saved = sys.dont_write_bytecode
        sys.dont_write_bytecode = True  # the tree under test (maybe the deployed plugin) is read, never written
        try:
            spec.loader.exec_module(mod)
        finally:
            sys.dont_write_bytecode = saved
        _EB_CACHE[key] = mod
    return _EB_CACHE[key]


def fts_id_sets(conn: sqlite3.Connection, eb) -> Dict[str, Any]:
    """A4. The FTS index holds exactly the indexable nodes, as ID SETS: the rowids of the rows `_fts_row_predicates`
    calls indexable equal the ids in `nodes_fts_docsize` (never `count(*)` on the external-content table, which
    reads `nodes` itself and cannot go red)."""
    try:
        cols = {r[1] for r in conn.execute("PRAGMA table_info(nodes)")}
        _exclude, indexable_sql = eb._fts_row_predicates(cols)
        sql = "SELECT rowid FROM nodes" + (f" WHERE {indexable_sql}" if indexable_sql else "")
        indexable = {r[0] for r in conn.execute(sql)}
        indexed = {r[0] for r in conn.execute("SELECT id FROM nodes_fts_docsize")}
    except sqlite3.Error as exc:
        return {"ok": None, "status": "unavailable", "reason": str(exc)}
    missing, extra = sorted(indexable - indexed), sorted(indexed - indexable)
    return {"ok": not missing and not extra, "status": "ok" if not missing and not extra else "mismatch",
            "indexable": len(indexable), "indexed": len(indexed), "n_missing": len(missing), "n_extra": len(extra),
            "missing": missing[:20], "extra": extra[:20]}


def vector_mirror(conn: sqlite3.Connection) -> Dict[str, Any]:
    """A4. The vector mirror equals the embedding column (ids with a 384-dim embedding in `nodes` = ids in
    `vec_nodes`). Reported, not green, when the store has no vec_nodes or this process cannot read it."""
    try:
        if not conn.execute("SELECT 1 FROM sqlite_master WHERE name='vec_nodes'").fetchone():
            return {"ok": None, "status": "not_applicable", "reason": "no vec_nodes table in this store"}
        mirrored = {r[0] for r in conn.execute("SELECT node_id FROM vec_nodes")}
        column = set()
        for nid, emb in conn.execute("SELECT id, embedding FROM nodes WHERE embedding IS NOT NULL"):
            try:
                vec = json.loads(emb)
            except (ValueError, TypeError):
                continue
            if isinstance(vec, list) and len(vec) == 384:
                column.add(nid)
    except sqlite3.Error as exc:
        return {"ok": None, "status": "unavailable", "reason": str(exc)}
    ok = mirrored == column
    return {"ok": ok, "status": "ok" if ok else "mismatch", "n_missing": len(column - mirrored),
            "n_extra": len(mirrored - column)}


# Each json_* call spells its guard out in the SAME string piece (a non-JSON metadata blob must not abort the
# query: tests/test_json_extract_metadata_guard_3485.py scans for exactly this form).
_CURSOR_READ_SQL = ("SELECT id, CASE WHEN json_type(CASE WHEN json_valid(metadata) THEN metadata END, "
                    "'$.special_moment_cursor') = 'integer' THEN "
                    "json_extract(CASE WHEN json_valid(metadata) THEN metadata END, '$.special_moment_cursor') "
                    "ELSE 0 END FROM nodes WHERE type='person' AND is_current=1")


def take_reading(db: Path, eb, *, readonly: bool, tracked_nodes=(), full: bool = True) -> Dict[str, Any]:
    """One reading of a store file: the O4 checks (when `full`) and the state the oracles read (every node's
    utility_score, every current person's cursor, the tracked nodes' rows). `readonly=False` is for a COPY made
    straight after a kill: SQLite's own WAL recovery runs on the copy, and that recovery is part of what is
    under test."""
    uri = Path(db).resolve().as_uri() + ("?mode=ro" if readonly else "")
    conn = sqlite3.connect(uri, uri=True, timeout=30)
    try:
        out: Dict[str, Any] = {"util": {}, "cursors": {}, "rows": {}}
        out["util"] = {r[0]: r[1] for r in conn.execute("SELECT id, utility_score FROM nodes")}
        out["cursors"] = {r[0]: int(r[1]) for r in conn.execute(_CURSOR_READ_SQL)}
        for nid in tracked_nodes:
            r = conn.execute("SELECT utility_score, importance_score, recall_turn FROM nodes WHERE id = ?",
                             (nid,)).fetchone()
            if r is not None:
                out["rows"][nid] = {"utility_score": r[0], "importance_score": r[1], "recall_turn": r[2]}
        out["node_count"] = len(out["util"])
        if full:
            ic = [r[0] for r in conn.execute("PRAGMA integrity_check")]
            out["integrity_check"] = "ok" if ic == ["ok"] else "; ".join(map(str, ic))[:300]
            out["foreign_key_check"] = [list(map(str, r)) for r in conn.execute("PRAGMA foreign_key_check")][:20]
            out["fts"] = eb.check_fts_integrity(conn, probe_k=None)
            out["fts_id_sets"] = fts_id_sets(conn, eb)
            out["vector_mirror"] = vector_mirror(conn)
            out["ok"] = (out["integrity_check"] == "ok" and not out["foreign_key_check"]
                         and out["fts"].get("status") == "ok" and out["fts_id_sets"].get("ok") is not False
                         and out["vector_mirror"].get("ok") is not False)
        return out
    finally:
        conn.close()


def _o4_view(reading: Dict[str, Any]) -> Dict[str, Any]:
    return {k: reading[k] for k in ("ok", "integrity_check", "foreign_key_check", "fts", "fts_id_sets",
                                    "vector_mirror", "node_count")}


def _diff_states(a: Dict[str, Any], b: Dict[str, Any]) -> List[str]:
    """What differs between two readings' data (utilities, cursors, node count): a recovery finding when the
    only thing between them is a restart."""
    out = []
    changed = sorted(k for k in set(a["util"]) | set(b["util"]) if a["util"].get(k) != b["util"].get(k))
    if changed:
        out.append(f"{len(changed)} node utility value(s) differ (first: {changed[:3]})")
    moved = sorted(k for k in set(a["cursors"]) | set(b["cursors"]) if a["cursors"].get(k) != b["cursors"].get(k))
    if moved:
        out.append(f"{len(moved)} person cursor(s) differ (first: {moved[:3]})")
    if a["node_count"] != b["node_count"]:
        out.append(f"node count {a['node_count']} -> {b['node_count']}")
    return out


# --- the workload -------------------------------------------------------------------------------


def pick_workload(snapshot: Path, ops: List[str], n: int, k: int, seed: int) -> Dict[str, Any]:
    """The plan, from the SNAPSHOT and the seed: for use_reward, n*k distinct current non-person nodes with a low
    utility (so no Q-update saturates), one per call; for advance_moment_cursor, n current person nodes with an
    object metadata (one per client, a chain of k compare-and-set calls from the person's own cursor)."""
    rng = random.Random(seed)
    conn = sqlite3.connect(snapshot.resolve().as_uri() + "?mode=ro", uri=True)
    try:
        plan: Dict[str, Any] = {"seed": seed, "n": n, "k": k}
        if "use_reward" in ops:
            cands = [r[0] for r in conn.execute(
                "SELECT id FROM nodes WHERE is_current=1 AND type != 'person' AND COALESCE(utility_score,0) < 0.9 "
                "ORDER BY id LIMIT 2000")]
            if len(cands) < n * k:
                raise HarnessError(f"the store holds {len(cands)} usable node(s); the plan needs {n * k}")
            plan["nodes"] = sorted(rng.sample(cands, n * k))
            plan["request_ids"] = [str(uuid.UUID(int=rng.getrandbits(128), version=4)) for _ in range(n * k)]
        if "advance_moment_cursor" in ops:
            people = [(r[0], int(r[1])) for r in conn.execute(
                "SELECT id, CASE WHEN json_type(CASE WHEN json_valid(metadata) THEN metadata END, "
                "'$.special_moment_cursor') = 'integer' THEN "
                "json_extract(CASE WHEN json_valid(metadata) THEN metadata END, '$.special_moment_cursor') "
                "ELSE 0 END FROM nodes WHERE type='person' AND is_current=1 AND "
                "json_type(CASE WHEN json_valid(metadata) THEN metadata END) = 'object' ORDER BY id")]
            if len(people) < n:
                raise HarnessError(f"the store holds {len(people)} current person node(s) with an object "
                                   f"metadata; the plan needs {n} (one per client)")
            plan["people"] = people[:n]
        return plan
    finally:
        conn.close()


def build_calls(plan: Dict[str, Any], method: str) -> List[List[Dict[str, Any]]]:
    """-> per client, its ordered calls."""
    n, k = plan["n"], plan["k"]
    out: List[List[Dict[str, Any]]] = []
    for c in range(n):
        calls = []
        for j in range(k):
            call_id = f"c{c}-j{j}"
            if method == "use_reward":
                idx = c * k + j
                rid = plan["request_ids"][idx]
                node = plan["nodes"][idx]
                calls.append({"call_id": call_id, "method": method, "request_id": rid, "node_ids": [node],
                              "params": {"node_ids": [node], "action": "mention", "request_id": rid}})
            else:
                pid, c0 = plan["people"][c]
                calls.append({"call_id": call_id, "method": method, "request_id": None, "person_id": pid,
                              "from_cursor": c0 + j, "params": {"person_id": pid, "from_cursor": c0 + j}})
        out.append(calls)
    return out


# --- the client process (hidden mode: `--stress-client PLAN.json`) ------------------------------------


def _stress_client_main(plan_path: str) -> int:
    """One client process: wait for GO, make its calls through the ack-log wrapper, report PHASE1_DONE, then on
    RETRY re-send every call that was not acked (same request_id), on STOP exit. No client logic changes: it calls
    `engramd_client.write` exactly as the hooks do."""
    plan = json.loads(Path(plan_path).read_text())
    sys.path.insert(0, plan["tree"])
    import engramd_client as ec
    sock = ec.socket_path_for_home(Path(plan["home"]))
    timeout = float(plan.get("timeout") or ec.OWNER_WRITE_CLIENT_TIMEOUT)
    log = AckLog(plan["ack_log"])

    def sender(call):
        return lambda: ec.write(call["method"], call["params"], request_id=call.get("request_id"),
                                timeout=timeout, socket_path=sock)

    print("READY", flush=True)
    if sys.stdin.readline().strip() != "GO":
        return 3
    classes: Dict[str, str] = {}
    seq = 0
    for call in plan["calls"]:
        _reply, entry = call_with_ack(log, client=plan["client"], seq=seq, call_id=call["call_id"], attempt=1,
                                      method=call["method"], params=call["params"],
                                      request_id=call.get("request_id"), send=sender(call))
        classes[call["call_id"]] = entry["class"]
        seq += 1
    print("PHASE1_DONE", flush=True)
    if sys.stdin.readline().strip() == "RETRY":
        for call in plan["calls"]:
            if classes[call["call_id"]] in ("ok", "replayed"):
                continue
            call_with_ack(log, client=plan["client"], seq=seq, call_id=call["call_id"], attempt=2,
                          method=call["method"], params=call["params"], request_id=call.get("request_id"),
                          send=sender(call), retry=True)
            seq += 1
    print("DONE", flush=True)
    log.close()
    return 0


class _StressClient:
    def __init__(self, idx: int, proc: subprocess.Popen):
        self.idx, self.proc = idx, proc
        self.events = {tag: threading.Event() for tag in ("READY", "PHASE1_DONE", "DONE")}
        self.thread = threading.Thread(target=self._pump, daemon=True)
        self.thread.start()

    def _pump(self) -> None:
        for raw in iter(self.proc.stdout.readline, b""):
            ev = self.events.get(raw.decode(errors="replace").strip())
            if ev is not None:
                ev.set()

    def send(self, text: str) -> None:
        try:
            self.proc.stdin.write((text + "\n").encode())
            self.proc.stdin.flush()
        except (OSError, ValueError):
            pass

    def reached(self, tag: str) -> bool:
        return self.events[tag].is_set() or self.proc.poll() is not None

    def stop(self) -> None:
        if self.proc.poll() is None:
            try:
                self.proc.kill()
            except OSError:
                pass
        try:
            self.proc.wait(timeout=10)
        except subprocess.TimeoutExpired:
            pass


def _wait_all(clients: List[_StressClient], tag: str, timeout: float) -> bool:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if all(c.reached(tag) for c in clients):
            return True
        time.sleep(0.02)
    return False


def _read_markers(path: Path) -> List[Dict[str, Any]]:
    return read_ack_lines(path)


def select_kill_marker(rows: List[Dict[str, Any]], target: str, kill_n: int):
    """-> (the marker row to kill on, overshot). The kill lands on the marker with n == kill_n exactly. If the
    reading has already moved PAST it (a marker of this target above kill_n and none equal), the window the
    scenario names has gone by: (None, True), no kill in a later window."""
    mine = [r for r in rows if r.get("target") == target]
    for r in mine:
        if int(r.get("n", 0)) == kill_n:
            return r, False
    return None, any(int(r.get("n", 0)) > kill_n for r in mine)


# --- one cell: a scenario on one method ---------------------------------------------------------


def _wait_ping(sc: Scratch, tree: Path, python: str, env: Dict[str, str], proc: subprocess.Popen,
               timeout: float = 30.0) -> Optional[str]:
    """None when the owner answers ping, else the reason."""
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if proc.poll() is not None:
            return f"the owner exited with {proc.returncode}"
        try:
            ping = subprocess.run([python, "-c", _PING_PY, str(tree), str(sc.home)], env=env,
                                  capture_output=True, timeout=15)
            if ping.returncode == 0:
                return None
        except subprocess.TimeoutExpired:
            pass
        time.sleep(0.2)
    return f"no ping answer within {timeout:g}s"


def run_cell(sc: Scratch, tree: Path, python: str, eb, rf: Dict[str, Any], rf_path: Path, scenario: str,
             method: str, plan: Dict[str, Any], *, suppress_retry: bool = False,
             inject_override: Optional[str] = None, procs: Optional[List[Any]] = None) -> Dict[str, Any]:
    """One scenario on one method, end to end. -> the cell record (verdict included)."""
    procs = procs if procs is not None else []
    cell_id = f"{scenario}/{method}"
    tag = cell_id.replace("/", "-")
    target, kill_n = STRESS_WINDOWS[(scenario, method)]
    if inject_override:
        target = inject_override
    control = (scenario, method) in STRESS_CONTROLS
    delay = float(rf["delay_s"])
    marker_wait = float(rf.get("marker_wait_s", STRESS_MARKER_WAIT_S))
    fresh_run(sc, "stress", False, {}, {})
    db = sc.home / "knowledge.db"
    work = sc.root / "stress" / tag
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    calls_by_client = build_calls(plan, method)
    flat = [c for cs in calls_by_client for c in cs]
    tracked_nodes = sorted({nid for c in flat for nid in c.get("node_ids", [])})
    before = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes, full=False)

    # 1. the injected owner (the stage-profile launcher's --serve-owner with the window marker)
    marker = work / "windows.jsonl"
    env = _child_env(sc, tree, python, with_instrument=False)
    profile_py = Path(__file__).resolve().parent / "engramd_stage_profile.py"
    log_path = sc.root / "owner.log"
    logf = open(log_path, "ab")
    try:
        owner = subprocess.Popen(
            [python, str(profile_py), "--serve-owner", "--owner-module", str(Path(tree) / "engramd_owner.py"),
             "--home", str(sc.home), "--records", str(work / "stage-records.jsonl"), "--inject", "{}",
             "--inject-fn", json.dumps({target: delay}), "--window-marker", str(marker)],
            stdin=subprocess.DEVNULL, stdout=logf, stderr=logf, env=env, start_new_session=True, close_fds=True)
    finally:
        logf.close()
    procs.append(owner)
    why = _wait_ping(sc, tree, python, env, owner)
    if why is not None:
        raise HarnessError(f"{cell_id}: the injected owner did not serve ({why}): "
                           f"{_tail(log_path.read_text(errors='replace'), 300)}")

    # 2. N client processes, released together
    clients: List[_StressClient] = []
    ack_paths: Dict[str, Path] = {}
    try:
        for c, calls in enumerate(calls_by_client):
            ack_paths[f"c{c}"] = work / f"acks-c{c}.jsonl"
            plan_file = work / f"plan-c{c}.json"
            plan_file.write_text(json.dumps({"client": f"c{c}", "home": str(sc.home), "tree": str(tree),
                                             "ack_log": str(ack_paths[f"c{c}"]), "calls": calls}))
            proc = subprocess.Popen([python, str(Path(__file__).resolve()), "--stress-client", str(plan_file)],
                                    stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                    env=env, cwd=str(work), start_new_session=True)
            procs.append(proc)
            clients.append(_StressClient(c, proc))
        if not _wait_all(clients, "READY", 60):
            raise HarnessError(f"{cell_id}: a client process never became ready")
        for cl in clients:
            cl.send("GO")

        # 3. the kill: only inside a window the harness has SEEN open
        marker_row: Optional[Dict[str, Any]] = None
        overshot = False
        deadline = time.monotonic() + marker_wait
        while time.monotonic() < deadline:
            marker_row, overshot = select_kill_marker(_read_markers(marker), target, kill_n)
            if marker_row is not None or overshot:
                break
            if all(cl.reached("PHASE1_DONE") for cl in clients):
                break  # every call is already answered: no window will open
            time.sleep(0.01)
        killed = False
        if marker_row is not None:
            owner.kill()
            owner.wait(timeout=10)
            killed = True
        reading1 = None
        if killed:
            r1 = work / "after-kill"
            r1.mkdir()
            for suffix in ("", "-wal", "-shm"):
                src = Path(str(db) + suffix)
                if src.exists():
                    shutil.copy2(src, r1 / ("knowledge.db" + suffix))
            reading1 = take_reading(r1 / "knowledge.db", eb, readonly=False, tracked_nodes=tracked_nodes)
        if not _wait_all(clients, "PHASE1_DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a client neither finished its calls nor exited")

        # 4. one restart; the idle reading (before any retry) isolates what the restart itself changed
        idle = None
        if killed:
            restart = ScratchOwner(sc, tree, python)
            procs.append(restart)
            if not restart.start():
                raise HarnessError(f"{cell_id}: the owner did not restart after the kill: {restart.reason}")
            idle = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes, full=False)
        else:
            restart = None
        for cl in clients:
            cl.send("STOP" if (suppress_retry or not killed) else "RETRY")
        if not _wait_all(clients, "DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a client neither finished its retries nor exited")
        # 5. a clean stop, then the second reading of the ORIGINAL, read-only
        clean_stop = None
        if restart is not None:
            restart.stop()
            clean_stop = True
        else:
            owner.terminate()
            try:
                owner.wait(timeout=10)
            except subprocess.TimeoutExpired:
                owner.kill()
                owner.wait(timeout=10)
        reading2 = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes)
    finally:
        for cl in clients:
            cl.stop()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)

    # 6. judge
    lines = [row for c in sorted(ack_paths) for row in read_ack_lines(ack_paths[c])]
    planned = {f"c{c}": len(calls) for c, calls in enumerate(calls_by_client)}
    lost = lost_report(planned, ack_paths)
    lost_total = sum(lost.values())
    acks: Dict[str, int] = {}
    for row in lines:
        acks[row["class"]] = acks.get(row["class"], 0) + 1
    by_call: Dict[str, List[Dict[str, Any]]] = {}
    for row in lines:
        by_call.setdefault(row["call_id"], []).append(row)

    def acked(call_id: str) -> bool:
        return any(r["class"] in ("ok", "replayed") for r in by_call.get(call_id, []))

    acked_fraction = sum(1 for c in flat if acked(c["call_id"])) / max(1, len(flat))
    floor = read_floor(rf_path, scenario)
    reds: List[str] = []
    problems_o1: List[str] = []
    problems_o5: List[str] = []

    def tally(reading_label: str, reading: Dict[str, Any], acked_fn) -> Dict[str, Any]:
        if method == "use_reward":
            out = oracle_use_reward(before["util"], reading["util"],
                                    [{"call_id": c["call_id"], "node_ids": c["node_ids"],
                                      "acked": acked_fn(c["call_id"])} for c in flat])
        else:
            out = oracle_cursor(before["cursors"], reading["cursors"],
                                [{"call_id": c["call_id"], "person_id": c["person_id"],
                                  "from_cursor": c["from_cursor"], "resolved": acked_fn(c["call_id"])}
                                 for c in flat])
        problems_o1.extend(f"{reading_label}: {p}" for p in out["o1"])
        problems_o5.extend(f"{reading_label}: {p}" for p in out["o5"])
        return out

    final = tally("after_restart", reading2, acked)
    touches_after_kill = None
    if reading1 is not None:
        killed_acked = lambda cid: any(r["class"] in ("ok", "replayed") and r["attempt"] == 1  # noqa: E731
                                       for r in by_call.get(cid, []))
        k1 = tally("after_kill", reading1, killed_acked)
        touches_after_kill = k1["touches_total"]
        expected = 0 if scenario == "S1" else 1
        if touches_after_kill != expected:
            reds.append(f"{scenario}: {touches_after_kill} write(s) survived the kill, expected {expected} "
                        f"({'a kill before COMMIT leaves the write absent' if scenario == 'S1' else 'exactly the write committed before the reply'})")
    reds.extend("O1 " + p for p in problems_o1)
    reds.extend("O5 " + p for p in problems_o5)
    for label, rd in (("after_kill", reading1), ("after_restart", reading2)):
        if rd is not None and not rd["ok"]:
            reds.append(f"O4 {label}: integrity={rd['integrity_check']} fk={rd['foreign_key_check']} "
                        f"fts={rd['fts'].get('status')} fts_id_sets={rd['fts_id_sets'].get('status')} "
                        f"vector={rd['vector_mirror'].get('status')}")
    if lost_total:
        reds_lost = f"lost {lost_total} call(s) (no ack line)"
    else:
        reds_lost = ""

    # O6: every forced replay (S2) is compared with the original ack, reconstructed from the first reading
    o6 = {"comparisons": 0, "equal": 0, "mismatches": []}
    forced_replay = scenario == "S2"
    if forced_replay and reading1 is not None:
        for c in flat:
            rows = by_call.get(c["call_id"], [])
            first = [r for r in rows if r["attempt"] == 1]
            second = [r for r in rows if r["attempt"] == 2 and r["class"] in ("ok", "replayed")]
            if not second or any(r["class"] in ("ok", "replayed") for r in first):
                continue
            replay = second[-1]["fields"]["result"]
            if method == "use_reward":
                nid = c["node_ids"][0]
                if _touch_count(before["util"].get(nid), reading1["util"].get(nid)) != 1:
                    continue  # the first attempt did not commit: this retry is a fresh apply, not a replay
                r = {nid: reading1["rows"][nid]}
                original = {"status": "ok", "result": {"updated": list(r), "bumped": len(r), "restamped": len(r),
                                                       "restamp_error": None, "rows": r, "duplicate": False}}
                cmp_ = o6_compare(method, original, {"status": "ok", "result": replay})
            else:
                if reading1["cursors"].get(c["person_id"], 0) < c["from_cursor"] + 1:
                    continue
                original = {"applied": True, "cursor": c["from_cursor"] + 1, "reason": None}
                cmp_ = o6_compare(method, original, replay)
            o6["comparisons"] += 1
            if cmp_["equal"]:
                o6["equal"] += 1
            else:
                o6["mismatches"].append({"call_id": c["call_id"], "kind": cmp_["kind"], "detail": cmp_["detail"]})
        if o6["mismatches"]:
            reds.append(f"O6 {len(o6['mismatches'])} replayed ack(s) differ from the original "
                        f"({o6['mismatches'][0]['call_id']})")

    marker_seen = marker_row is not None
    if overshot:
        reds.append(f"the window ordinal {kill_n} on {target} was overshot (a later marker was already open): "
                    "no kill was made")
    verdict, why = decide_verdict(marker_seen=marker_seen, kill_scenario=True, forced_replay=forced_replay,
                                  o6_comparisons=o6["comparisons"], acked_fraction=acked_fraction, floor=floor,
                                  control=control, reds=reds)
    unacked = {}
    for c in flat:
        if not acked(c["call_id"]):
            cls = (by_call.get(c["call_id"]) or [{"class": "lost"}])[-1]["class"]
            unacked[cls] = unacked.get(cls, 0) + 1
    findings = _diff_states(reading1, idle) if (reading1 is not None and idle is not None) else []
    return {
        "id": cell_id, "scenario": scenario, "method": method, "verdict": verdict, "reasons": [why] + reds if why else reds,
        "control": control, "suppress_retry": suppress_retry, "window": {"target": target, "kill_at_n": kill_n},
        "marker": {"required": True, "seen": marker_seen, "row": marker_row, "killed": killed},
        "o1": {"ok": not problems_o1, "problems": problems_o1},
        "o3": {"unacked_by_class": unacked, "present_unacked": final.get("present_unacked", 0)},
        "o4": {"reading1": _o4_view(reading1) if reading1 else None, "reading2": _o4_view(reading2)},
        "o5": {"ok": not problems_o5, "problems": problems_o5},
        "o6": o6,
        "readings": {"after_kill": {"touches_total": touches_after_kill},
                     "restart_idle": {"present": idle is not None},
                     "after_restart": {"touches_total": final["touches_total"]}},
        "recovery_findings": findings,
        "acks": acks, "lost": lost_total, "lost_by_client": lost, "lost_note": reds_lost,
        "liveness": {"acked_fraction": round(acked_fraction, 4), "floor": floor},
        "clean_stop": clean_stop, "planned_calls": len(flat),
    }


# --- the campaign -------------------------------------------------------------------------------


def campaign_verdict(cells: List[Dict[str, Any]]) -> Tuple[str, str, int]:
    """-> (verdict, reason, exit code). A control cell that is red is the control FIRING, not a failure of the
    campaign; its own row still reads `red`. A campaign that ran no cell, or that lacks any control cell, is BLIND
    (design section 4: a mutant that is not shown red is blind): nothing here was shown to be able to fail."""
    if not cells:
        return "BLIND", "no cells ran: nothing was shown", EXIT_STRESS_BLIND
    for want, code in (("BLIND", EXIT_STRESS_BLIND), ("NOT A PASS", EXIT_STRESS_NOT_A_PASS)):
        hit = [c["id"] for c in cells if c["verdict"] == want]
        if hit:
            return want, f"{want}: {', '.join(hit)}", code
    missing = sorted(f"{s}/{m}" for s, m in STRESS_CONTROLS
                     if not any(c["id"] == f"{s}/{m}" and c["control"] for c in cells))
    if missing:
        return "BLIND", (f"the control cell(s) {', '.join(missing)} did not run: m1 was not shown red, so the "
                         "oracle was not shown able to fail"), EXIT_STRESS_BLIND
    if not any(not c["control"] for c in cells):
        # placed after "missing control" and before "red": the control alone shows the oracle sees m1 and says
        # nothing about anything else, so exit 0 would claim more than was shown. By here every non-control cell
        # (if any) is PASS or red, so "a non-control cell ran and passed" is "there is a non-control cell and
        # none is red".
        return "BLIND", ("only the control ran: the oracle was shown to see m1 and nothing else was shown "
                         "(run at least one non-control cell)"), EXIT_STRESS_BLIND
    reds = [c["id"] for c in cells if c["verdict"] == "red" and not c["control"]]
    if reds:
        return "red", f"red: {', '.join(reds)}", EXIT_FAIL
    return "PASS", "", EXIT_PASS


def format_stress_report(rep: Dict[str, Any]) -> str:
    lines = ["Stress test slice 1 (part of #2652, job B)",
             f"seat:          {rep['seat']}",
             f"builds:        harness sqlite {rep['builds']['harness']}; client {rep['builds']['client']}; "
             f"owner {rep['builds']['owner']}",
             f"deployed tag:  {rep['deployed_tag']}",
             f"tree:          {rep['tree']}",
             f"store source:  {rep['run_file']['store_source']}",
             f"N={rep['run_file']['n']} seed={rep['run_file']['seed']} mix={rep['run_file']['mix']} "
             f"floors={rep['run_file']['floors']}",
             f"run file:      {rep['run_file_path']}"]
    pre = rep.get("pre_run_o4")
    if pre:
        lines.append("pre-run O4:    " + pre["note"])
    lines.append("")
    for c in rep["cells"]:
        tag = " [control: m1, O1 must be red]" if c["control"] else ""
        lines.append(f"{c['verdict']:<10} {c['id']}{tag}  acked={c['liveness']['acked_fraction']}"
                     f"/{c['liveness']['floor']} lost={c['lost']} o6={c['o6']['equal']}/{c['o6']['comparisons']}")
        for r in c["reasons"][:4]:
            lines.append(f"           - {r}")
        if c["recovery_findings"]:
            lines.append("           recovery findings: " + "; ".join(c["recovery_findings"]))
    lines += ["", "not covered in slice 1: " + "; ".join(list(rep.get("not_in_slice_1", []))
                                                       + ["uncovered owner write methods (no effect rule): "
                                                          + (", ".join(rep.get("uncovered_write_methods", []))
                                                             or "none")])
              + "; the vector part of O4 reads not_applicable when the store has no vec_nodes"]
    camp = rep["campaign"]
    lines += [f"campaign: {camp['verdict']} (control fired: {camp['control_fired']}) -> exit {camp['exit']}"]
    if camp.get("reason"):
        lines.append("           " + camp["reason"])
    return "\n".join(lines)


def _run_stress(args, live_home: Path, tree: Path, python: str, base: Path) -> int:
    ops = [o.strip() for o in (args.stress_ops or ",".join(STRESS_DEFAULT_OPS)).split(",") if o.strip()]
    scenarios = [s.strip() for s in (args.stress_scenarios or ",".join(STRESS_SCENARIOS)).split(",") if s.strip()]
    procs: List[Any] = []
    sc: Optional[Scratch] = None
    try:
        unknown = [s for s in scenarios if s not in STRESS_SCENARIOS]
        if unknown:
            raise Refused(f"scenario(s) {', '.join(unknown)} are not in slice 1 (S1 and S2 only; S0 and S3-S8 are "
                          "later slices and are not stubbed)")
        preflight(live_home, base, [], tree, python, args.report)            # C1, unchanged
        if args.stress_run_file:
            try:
                check_report_path(args.stress_run_file, live_home, base)
            except Refused as exc:
                raise Refused(str(exc).replace("--report", "--stress-run-file")) from None
        write_methods = load_write_methods(tree, python)
        require_effect_rules(ops, write_methods)                             # C-e: before anything starts
        if "use_reward" in ops and "S2" in scenarios:
            m1_premise_check(tree)                                           # C-g
        overrides = json.loads(args.stress_inject_override) if args.stress_inject_override else {}
        base.mkdir(parents=True, exist_ok=True)
        sc = Scratch(Path(tempfile.mkdtemp(prefix="bA-", dir=str(base))))
        check_layout(sc, live_home, args.report)
        if args.stress_run_file:
            check_report_path(args.stress_run_file, live_home, base, scratch_root=sc.root)
        take_snapshot(live_home / "knowledge.db", sc.snapshot)
        eb = _load_engram_backup(tree)

        # A4: read the scratch store BEFORE any traffic; print legacy pollution, rebuild, read again; start only
        # from a clean index
        prep = sqlite3.connect(str(sc.snapshot))
        try:
            # check_fts_integrity sweeps `nodes_fts_vocab`; it is a derived fts5vocab view that engram_idf creates
            # lazily, so a snapshot of a seat that never ran an idf reader lacks it and the sweep would answer
            # "unavailable". Created on the SCRATCH copy only, and said so below.
            made_vocab = False
            if (prep.execute("SELECT 1 FROM sqlite_master WHERE name='nodes_fts'").fetchone()
                    and not prep.execute("SELECT 1 FROM sqlite_master WHERE name='nodes_fts_vocab'").fetchone()):
                prep.execute("CREATE VIRTUAL TABLE nodes_fts_vocab USING fts5vocab(nodes_fts, 'row')")
                prep.commit()
                made_vocab = True
        finally:
            prep.close()
        pre = take_reading(sc.snapshot, eb, readonly=False)
        pre_note = "clean before the run" + ("; created nodes_fts_vocab on the scratch copy (the store had none)"
                                             if made_vocab else "")
        if pre["fts_id_sets"].get("ok") is False:
            first = pre["fts_id_sets"]
            note = (f"legacy index pollution: {first['n_extra']} row(s) indexed that should not be, "
                    f"{first['n_missing']} indexable row(s) missing; rebuilding the copy's index")
            print(f"{PROG}: {note}")
            eb.rebuild_fts_index(str(sc.snapshot))
            pre = take_reading(sc.snapshot, eb, readonly=False)
            if pre["fts_id_sets"].get("ok") is False:
                raise HarnessError("the index is not clean after rebuild_fts_index (a finding about the rebuild): "
                                   "no run")
            pre_note = note + "; clean after the rebuild" + ("; created nodes_fts_vocab on the scratch copy"
                                                             if made_vocab else "")
        if pre["integrity_check"] != "ok":
            raise HarnessError(f"the scratch store fails integrity_check before any traffic ({pre['integrity_check']})")

        store_bytes = sc.snapshot.stat().st_size
        rf_path = Path(args.stress_run_file).expanduser() if args.stress_run_file else sc.root / "run-file.json"
        write_run_file(rf_path, seed=args.stress_seed, n=STRESS_N, calls_per_client=STRESS_CALLS,
                       scenarios=scenarios, floors=STRESS_FLOORS, delay_s=STRESS_DELAY_S, ops=ops,
                       store_source=f"SQLite backup-API snapshot of the seat's store ({store_bytes} bytes)",
                       marker_wait_s=float(args.stress_marker_wait or STRESS_MARKER_WAIT_S))
        rf = json.loads(rf_path.read_text())
        plan = pick_workload(sc.snapshot, ops, rf["n"], rf["calls_per_client"], rf["seed"])

        cells = []
        for scenario in scenarios:
            for method in ops:
                cells.append(run_cell(sc, tree, python, eb, rf, rf_path, scenario, method, plan,
                                      suppress_retry=bool(args.stress_suppress_retry),
                                      inject_override=overrides.get(f"{scenario}/{method}"), procs=procs))
    except Refused as exc:
        print(f"{PROG}: refused -- {exc}", file=sys.stderr)
        return EXIT_REFUSED
    except (HarnessError, MutantNotApplied) as exc:
        print(f"{PROG}: error -- {exc}", file=sys.stderr)
        return EXIT_HARNESS
    except Exception as exc:  # OSError and anything else unexpected: the harness failed
        print(f"{PROG}: error -- harness failure ({type(exc).__name__}: {' '.join(str(exc).split())})",
              file=sys.stderr)
        return EXIT_HARNESS
    finally:
        held = _ignore_signals()
        try:
            for p in procs:
                try:
                    if isinstance(p, ScratchOwner):
                        p.stop()
                    elif p.poll() is None:
                        p.kill()
                except Exception:
                    pass
            if sc is not None and not args.keep_scratch:
                shutil.rmtree(sc.root, ignore_errors=True)
        finally:
            _restore_signals(held)

    verdict, reason, code = campaign_verdict(cells)
    sqlite_v = _sqlite_version(python)
    report = {
        "mode": "stress", "slice": 1, "seat": socket.gethostname(), "python": sys.version.split()[0],
        "builds": {"harness": sqlite3.sqlite_version, "client": sqlite_v, "owner": sqlite_v},
        "deployed_tag": _deployed_tag(live_home), "tree": str(tree), "run_file": rf, "run_file_path": str(rf_path),
        "pre_run_o4": {"note": pre_note, "fts_id_sets": pre["fts_id_sets"], "vector_mirror": pre["vector_mirror"]},
        "cells": cells,
        "campaign": {"verdict": verdict, "reason": reason, "exit": code,
                     "control_fired": any(c["control"] and c["verdict"] == "red" for c in cells)},
        "uncovered_write_methods": uncovered_write_methods(write_methods),
        "not_in_slice_1": ["S0", "S3", "S4", "S5", "S6", "S7", "S8", "O2", "m2", "m3", "phase-2 tool paths",
                           "real hook processes (the clients call engramd_client.write directly)"],
    }
    report = tilde_home(report)
    print(format_stress_report(report))
    if args.report:
        try:
            write_report_atomically(args.report, json.dumps(report, indent=2) + "\n")
        except OSError as exc:
            print(f"{PROG}: error -- cannot write the report ({exc})", file=sys.stderr)
            return EXIT_HARNESS
    return code


if __name__ == "__main__":
    sys.exit(main())
