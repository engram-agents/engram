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

`--stress` (the #2652 owner write-path stress test, slices 1 and 2; see the STRESS MODE section at the end of this
file) runs S1..S6 (S6 at two delay levels; S4 on use_reward only) on use_reward and advance_moment_cursor against a
real scratch owner, with the same C1 refusals and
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
import select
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
  --stress (the #2652 stress test, slices 1 and 2) adds:
  6  NOT A PASS: a cell fell below its liveness floor (computed after the retry, so only a restarted owner
     that fails to answer the retries gets here); the oracle never ran
  7  BLIND: a kill whose window marker never appeared (slice 2: an S6 delay that did not apply, an S4 race whose
     requests never overlapped, an S5 whose observed preconditions were not seen), a forced replay with no O6
     comparison, a control (m1, S2/use_reward) not shown red by O1, or a campaign with no cells or without the
     control cell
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
                   help=STRESS_HELP)
    p.add_argument("--stress-run-file", help="--stress: where the run file (N, mix, seed, liveness floors, store "
                                             "source) is written before the run; held to the --report rule")
    p.add_argument("--stress-ops", help="--stress: comma-separated owner write ops to run (default: "
                                        + ",".join(STRESS_DEFAULT_OPS) + "); an op with no effect rule is refused")
    p.add_argument("--stress-scenarios", help="--stress: comma-separated scenarios (default: S1,S2,S3,S4,S5,S6; S6 runs at two delay levels)")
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
# STRESS MODE (`--stress`): the #2652 owner write-path stress test, slices 1 and 2 (job B)
# =====================================================================================================
#
# Design: engram#2652, comment 7638488361 (Borges v1) and Zephyr's A1-A6 (comment 7638513560). Slice 1:
# scenarios S1 (owner SIGKILL before COMMIT) and S2 (SIGKILL after COMMIT, before the reply), on the two owner
# writes that have an effect rule (`use_reward`, `advance_moment_cursor`), with N=4 client processes against one
# REAL owner, on a scratch copy of a backup-API snapshot. S2 on `use_reward` is the LOST ACK: the kill lands after the
# read-back verdict is written and before the reply, so the retry is a verified replay. `S2-unverdicted` (use_reward
# only) kills after COMMIT and before the verdict is stored: exactly one application, and the retry is answered
# committed-but-unverified. m1 is a mutant tree applied on purpose (M1_EDITS: use_reward's ledger lookup and record
# off), run as its own cell `S2-m1/use_reward`: it is the CONTROL and O1 MUST be red there. Slice 2 adds S3 (the reply is lost, the owner
# is alive), S4 (the same request raced; use_reward only), S5 (restart under traffic) and S6 (slow disk, at two
# levels): see `run_cell_s3` .. `run_cell_s6`. S5 and S6-over state their liveness floors on the fraction of calls
# that END in a classed outcome (STRESS_FLOOR_BASIS), because they expect timeouts and refusals.
#
# Not in slices 1-2, and not stubbed as passing: S0, S7, S8, the phase-2 tool paths, O2, m2, m3.
#
# What a verdict means. Exactly four: PASS, red, BLIND, NOT A PASS.
#   BLIND       the instrument could not see: a kill scenario whose window-open marker never appeared (the kill
#               did not land where the scenario says), a forced replay (S2) that produced no O6 comparison, an
#               S2-unverdicted cell that saw no retry of the killed write, or a control (m1) that stayed green.
#   NOT A PASS  below the scenario's liveness floor (minimum acked fraction, written in the run file BEFORE the
#               run): the oracle never got to run. Not red, not PASS.
#   red         an oracle (O1, O4, O5, O6, or the scenario's own expectation) fired.
#   PASS        none of the above.
# Precedence when several hold: marker-missing BLIND, zero-O6 BLIND, NOT A PASS, control-stayed-green BLIND,
# red, PASS (see `decide_verdict`).

EXIT_STRESS_NOT_A_PASS, EXIT_STRESS_BLIND = 6, 7
STRESS_VERDICTS = ("PASS", "red", "BLIND", "NOT A PASS")
REPLY_CLASSES = ("ok", "replayed", "rejected", "unavailable", "indeterminate", "timeout")
STRESS_SCENARIOS = ("S1", "S2", "S3", "S4", "S5", "S6")   # the names a run accepts; S6 is two cells (below)
# The scenario ids of the CELLS: S6 (slow disk) runs at two levels, each its own cell with its own floor and verdict.
STRESS_CELL_SCENARIOS = ("S1", "S2", "S2-unverdicted", "S3", "S4", "S5", "S6-under", "S6-over")
STRESS_DEFAULT_OPS = ("use_reward", "advance_moment_cursor")
STRESS_N = 4                 # client processes (slice 1: fixed small N, written in the run file)
STRESS_CALLS = 2             # calls per client
STRESS_SEED = 20261212       # fixed seed, written in the run file
STRESS_DELAY_S = 0.5         # the injected delay: under the 2.0 s client write deadline, so the victim still waits
# Minimum fraction per cell scenario, and WHAT it is a fraction of. `acked`: calls acked at any attempt. `classed`
# (S5, S6-over, which expect timeouts and refusals): calls that END in a classed outcome (an outcome line in the ack
# log) -- NOT acked. The basis is written into the run file next to the floor.
STRESS_FLOORS = {"S1": 0.75, "S2": 0.75, "S2-unverdicted": 0.75, "S3": 0.75, "S4": 0.75, "S5": 0.75,
                 "S6-under": 0.75, "S6-over": 0.75}
STRESS_FLOOR_BASIS = {"S1": "acked", "S2": "acked", "S2-unverdicted": "acked", "S3": "acked", "S4": "acked",
                      "S5": "classed", "S6-under": "acked", "S6-over": "classed"}
STRESS_CLIENT_DEADLINE_S = 2.0   # engramd_client.OWNER_WRITE_CLIENT_TIMEOUT (copied, not imported: pinned by a test)
# S6's two levels, written in the run file before the run and read back from it. `under` is below the client
# deadline AND small enough that the writers queued on the owner's lock (it holds the lock for the delay) stay inside
# its 1.0 s lock-wait budget: 3 x 0.2 = 0.6 s < 1.0 s. (The slice-1 STRESS_DELAY_S 0.5 does not: the third queued
# writer would wait 1.0 s and get `busy`, an error in a level that must show none.) `over` is above the deadline.
STRESS_S6_LEVELS = {"under": 0.2, "over": 2.5}
STRESS_S3_DELAY_S = 0.25         # S3's window: long enough for the harness to see the marker and kill (a poll is 10 ms),
                                 # short enough that 3 x 0.25 s of queued writers stay inside the owner's 1.0 s lock wait
STRESS_S6_MARGIN_FRAC = 0.5      # the slowest call must exceed the baseline by this fraction of min(delay, deadline)
STRESS_HANG_SLACK_S = 1.0        # a call may run this long past the client deadline before it is a hang
STRESS_S5_CALLS = 240            # loop calls per S5 client (the loop ends at STOP, not at exhaustion)
STRESS_S5_NODES_PER_CLIENT = 8   # each S5 client rotates over this many nodes (a node may be touched many times)
STRESS_S5_PACE_S = 0.05          # client pacing between calls (a client's own rhythm, never a kill trigger)
STRESS_S5_BACKOFF_S = 0.25       # client pause after a call that did not get an answer
STRESS_S5_PHASE_WAIT_S = 60.0    # how long S5 waits for an OBSERVED state (clients acking, failing, reconnecting) before it
                                 # records the precondition as not met; written to the run file, read back by the runner
STRESS_S5_TERM_WAIT_S = 30.0     # how long the SIGTERMed owner has to exit
STRESS_S5_ATTEMPT_WAIT_S = 30.0  # how long a second start has to exit, or to be seen serving, before it is a hang
# The point `after_sigterm` needs the old owner to be observably "in cleanup, lock still held". A plain owner's cleanup is
# over in tens of milliseconds (measured: a second start released the instant the SIGTERM was sent WON the lock), so the
# FIRST owner of the cell runs under the stage-profile launcher with a delay on the call that closes its store
# connections, which `_cleanup` makes just BEFORE it releases the maintenance lock. The launcher writes a window marker
# when that call returns (the owner's own state, as in S3/S4/S6) and then waits; the second start is released on that
# marker. The delay is the owner's, not a harness clock: the harness never sleeps to reach the point.
S5_CLEANUP_TARGET = "engramd_owner:EngramdOwner._close_store_connections_locked"
STRESS_S5_CLEANUP_DELAY_S = 3.0
# The point `after_lock_taken` has the same need: on a small store the owner binds its socket within milliseconds of
# taking the lock. The RESTARTED owner runs under the launcher with a delay on `_check_stale_socket_or_raise`, the call
# `start()` makes right after the lock and before it opens its connections or binds: the marker means "past the lock
# step, socket not bound", and the holder file then names the owner (checked, not assumed).
S5_RESTART_TARGET = "engramd_owner:EngramdOwner._check_stale_socket_or_raise"
STRESS_S5_RESTART_DELAY_S = 3.0
# S5's second-owner attempts INSIDE the restart gap (the design's S5 row: "a second owner start inside the window").
# Each point is entered on an observed state, never on a clock (see run_cell_s5).
S5_POINTS = ("after_sigterm", "after_exit", "after_lock_taken")
S5_POINT_TEXT = {
    "after_sigterm": "right after the SIGTERM is sent: the old owner is still up and cleaning up, so it still holds "
                     "the store-maintenance lock",
    "after_exit": "after the old owner has exited and before the harness restarts it: nobody holds the lock",
    "after_lock_taken": "after the restarted owner has taken the lock (its start-up marker, and the holder file names "
                        "it) and before its socket is bound",
}
STORE_MAINT_LOCKDIR_SUFFIX = ".maint.lockdir"   # engram_core.STORE_MAINT_LOCK_SUFFIX (copied, not imported)
STORE_MAINT_HOLDER_NAME = "holder"              # engram_core.SETUP_LOCK_HOLDER_NAME (copied, not imported)
STRESS_EXIT_STORE_MAINTENANCE = 6   # engramd_owner.EXIT_STORE_MAINTENANCE (copied, not imported)
S4_REFUSAL_CODE = "use_reward_request_id_reused"   # engramd_owner.py, `_handle_use_reward`'s dedupe_check
STRESS_MARKER_WAIT_S = 20.0
STRESS_PHASE_WAIT_S = 90.0
ALPHA_MENTION = 0.10         # USE_ALPHA["mention"]: the Q-update the O1 rule inverts (copied, not imported)
# The window each kill scenario waits for: (scenario, method) -> (module:attr target, marker ordinal to kill at).
# S1 lands inside the op's execute step, before COMMIT. S2 lands on a call that runs only AFTER the commit and
# before the reply: `_moment_cursor_readback` (called only on an applied advance) and, for use_reward, `_ledger_settle`
# (the verdict is stored, the ack is not sent). S2-unverdicted lands on the SECOND `_use_reward_read_rows` of a write
# (the first is the pre-commit "expected" read, the second the post-commit read-back): committed, no verdict stored.
STRESS_WINDOWS: Dict[Tuple[str, str], Tuple[str, int]] = {
    ("S1", "use_reward"): ("engramd_owner:er.use_reward", 1),
    ("S1", "advance_moment_cursor"): ("engramd_owner:emc.advance_moment_cursor", 1),
    ("S2", "use_reward"): ("engramd_owner:EngramdOwner._ledger_settle", 1),
    ("S2-unverdicted", "use_reward"): ("engramd_owner:EngramdOwner._use_reward_read_rows", 2),
    ("S2", "advance_moment_cursor"): ("engramd_owner:EngramdOwner._moment_cursor_readback", 1),
}
# Slice 2's injected function for S3, S4 and S6, per method. The wrapper in engramd_stage_profile writes the window
# marker after the real call returns, then sleeps, so each target is a call that runs INSIDE the owner's write lock
# AFTER the COMMIT: the window is "committed, reply not yet sent", the owner holds the lock for the delay, and one
# call of the function is one write. use_reward: the op's `_use_reward_execute` (a replay is answered by the dedupe
# BEFORE it, so a retry that replays is not delayed). advance_moment_cursor: `_moment_cursor_readback`, which runs only
# on an APPLIED advance (the `_*_execute` wrapper would also delay the stale answer a retry gets, and so delay the
# very replay the scenario watches). `sqlite3.Connection.commit` itself is a C method and cannot be wrapped on an
# instance, and the owner has no Python-level WAL-checkpoint call at all (SQLite checkpoints inside the commit): both
# are reported as not covered (see S6_NOT_COVERED).
STRESS_EXECUTE_TARGETS = {
    "use_reward": "engramd_owner:EngramdOwner._use_reward_execute",
    "advance_moment_cursor": "engramd_owner:EngramdOwner._moment_cursor_readback",
}
for _sc in ("S3", "S4", "S6-under", "S6-over"):
    for _m, _t in STRESS_EXECUTE_TARGETS.items():
        STRESS_WINDOWS[(_sc, _m)] = (_t, 1)
S6_NOT_COVERED = {
    "fsync": "the delay slows the Python call, not the device, so fsync behaviour on a truly slow disk is not covered "
             "(a real slow device needs root and is not used)",
    "wal_checkpoint": "the delay is not on a WAL checkpoint: the owner has no Python-level checkpoint call to wrap "
                      "(SQLite checkpoints inside the C commit; there is no Python-level wal_checkpoint call in "
                      "engramd_owner.py), and sqlite3.Connection.commit cannot be wrapped on an instance. The nearest "
                      "deterministic point is a call that returns after the commit while the owner holds the writer "
                      "lock (STRESS_EXECUTE_TARGETS)",
    "commit_slow": "every S6 delay sits AFTER the COMMIT (the injected call runs after it, inside the writer lock): a "
                   "client timeout that fires before a slow commit has finished is not exercised, because the commit "
                   "itself cannot be delayed (sqlite3.Connection.commit is a C method)",
}
STRESS_HELP = ("the #2652 owner write-path stress test against a real scratch owner, on use_reward and "
               "advance_moment_cursor: S1 owner SIGKILL before COMMIT, S2 SIGKILL after COMMIT before the reply "
               "(a lost ack, plus on use_reward the window before the verdict is stored and the m1 control), "
               "S3 reply lost with the owner alive, S4 the same request raced, S5 restart under traffic (SIGTERM, "
               "SIGKILL, second-owner starts inside the restart gap), S6 slow disk at two delay levels; uses "
               "--live-home, --tree, --report, --python and --scratch-base as above, with the same C1 refusals")


def stress_not_covered() -> List[str]:
    """What the stress campaign does NOT cover, printed in the report (key `not_covered`)."""
    return ["S0", "S7", "S8", "O2", "m2", "m3", "phase-2 tool paths",
            "real hook processes (the clients call engramd_client.write directly)",
            "S6: fsync on a slow device and a delay on the WAL checkpoint (no Python-level point)",
            "S6 commit_slow: " + S6_NOT_COVERED["commit_slow"]]
STRESS_CONTROLS = {("S2-m1", "use_reward")}   # m1: the mutant below; O1 must be red here
# m1, applied on purpose to a scratch copy of the tree: use_reward neither looks its request id up in the write ledger
# nor records it, so a retry applies again. The third edit keeps the first ack an ack: with no row written, the
# verdict's "the ledger row is there" check would answer every first call unverified.
M1_EDITS: List[Tuple[str, str]] = [
    ("self._use_reward_execute(conn, guard, node_ids, action, entry),\n"
     "            intercept=lambda: self._ledger_lookup(entry, reused))",
     "self._use_reward_execute(conn, guard, node_ids, action, entry),\n"
     "            intercept=lambda: None)  # m1: no ledger lookup"),
    ("self._ledger_insert(conn, entry, ok_reply(expected))", "pass  # m1: no ledger record"),
    ("verdict = self._ledger_verdict(\n"
     "                conn, entry, not found, lambda fresh: not problems(self._use_reward_read_rows(fresh, unique_ids)))",
     "verdict = LEDGER_DURABLE if not found else \"not_durable\"  # m1: there is no row to require"),
]
S2_UNVERDICTED_WANT = ("indeterminate", "readback_mismatch", "committed_unverified")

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
        fields = {"reason": result.reason, "detail": getattr(result, "detail", None), "commit": commit}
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
    t_send = time.monotonic()   # G6: compared across processes (S4 overlap, S6 hang, S5 marks); differences/order only
    reply = send()
    t_reply = time.monotonic()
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
                   acked_fraction: float, floor: float, control: bool, reds: List[str],
                   window_label: Optional[str] = None) -> Tuple[str, str]:
    """One cell's verdict, one of STRESS_VERDICTS, with the reason. Precedence: a kill that never landed (BLIND),
    a forced replay with no O6 comparison (BLIND), below the liveness floor (NOT A PASS: the oracle never got to
    run, so a red read from such a run is not a finding either), a control that stayed green (BLIND), red, PASS."""
    if kill_scenario and not marker_seen:
        if window_label is not None:   # slice 2: the scenario names its own window (an S6 delay is no kill)
            return "BLIND", f"the scenario's window was never seen ({window_label}): the instrument could not see it"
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
        return "BLIND", "the control stayed green: O1 must be red on m1, so the oracle is blind here"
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


# --- slice 2: the scenario set, the levels, and the pure judges ---------------------------------------


def expand_scenarios(names: List[str]) -> List[str]:
    """The scenario names a run asked for -> the CELL scenario ids, in order (S6 becomes its two levels). A name
    that is not S1..S6 (S0, S7, S8 are later slices and are NOT stubbed) is refused, naming it."""
    unknown = [s for s in names if s not in STRESS_SCENARIOS]
    if unknown:
        raise Refused(f"scenario(s) {', '.join(unknown)} are not in slices 1-2 (S1..S6 only; S0, S7 and S8 are later "
                      "slices and are not stubbed)")
    out: List[str] = []
    for s in names:
        out.extend(["S6-under", "S6-over"] if s == "S6" else ["S2", "S2-unverdicted"] if s == "S2" else [s])
    return out


def not_applicable_cells(scenarios: List[str], ops: List[str]) -> List[Dict[str, str]]:
    """Cells the request names that have no meaning, stated in the report and never run or passed: S4 on
    advance_moment_cursor (no request id to reuse; its replay is the compare-and-set that S2/S3 already exercise), and
    S2-unverdicted on it (it stores no verdict, so it has no window before one)."""
    out = []
    if ("S2" in scenarios or "S2-unverdicted" in scenarios) and "advance_moment_cursor" in ops:
        out.append({"id": "S2-unverdicted/advance_moment_cursor", "reason": "not applicable: no verdict is stored"})
    if "S4" in scenarios and "advance_moment_cursor" in ops:
        out.append({"id": "S4/advance_moment_cursor", "reason": "not applicable: no request id"})
    return out


def s6_levels(rf: Dict[str, Any]) -> Dict[str, float]:
    """The two S6 delay levels, READ BACK from the run file (written before the run), never from the constants."""
    lv = rf["s6_levels"]
    return {"under": float(lv["under"]), "over": float(lv["over"])}


def delay_applied(*, markers, latencies, baseline_s: float, delay_s: float, margin_frac: float,
                  deadline_s: float, all_markers=None) -> Tuple[bool, str]:
    """C2-e. An S6 delay applied only if (1) the owner's marker file shows the injected function ran and (2) the
    slowest call is above the baseline by `margin_frac` of min(delay, client deadline) (an over-deadline delay is
    seen by the client as the deadline). Either missing: not applied, with the reason. `markers` are the ones read
    at the end of the first round, before any retry: `latencies` are first attempts only, so a marker that only a
    retry wrote does not count. `all_markers` (the read after the retries) only words the reason."""
    if not markers:
        if all_markers:
            return False, ("no window marker: the injected function had not run by the end of the first round "
                           f"({len(all_markers)} marker(s), all written after it)")
        return False, "no window marker: the injected function never ran in the owner"
    need = baseline_s + margin_frac * min(delay_s, deadline_s)
    top = max(latencies) if latencies else 0.0
    if top < need:
        return False, (f"latency not above the baseline by the margin: slowest call {top:.3f}s < baseline "
                       f"{baseline_s:.3f}s + {margin_frac:g} x min(delay {delay_s:g}s, deadline {deadline_s:g}s)")
    return True, ""


def call_report(rows: List[Dict[str, Any]], *, deadline_s: float, slack_s: float = STRESS_HANG_SLACK_S) -> Dict[str, Any]:
    """C2-d. The per-call report of a loop client's ack log: `launch` stamps (written BEFORE the call) and outcome
    lines (written after it, with a `class`). A launch with no outcome line is `lost`; an outcome whose reply came
    more than deadline + slack after its send is a hang (named). The classed fraction is outcomes over launches."""
    launches = [r for r in rows if r.get("kind") == "launch"]
    outcomes: Dict[str, Dict[str, Any]] = {}
    for r in rows:
        if r.get("class"):
            outcomes[r["call_id"]] = r
    launched_ids = [r["call_id"] for r in launches]
    lost = [cid for cid in launched_ids if cid not in outcomes]
    hangs = [{"call_id": cid, "duration_s": round(o["t_reply"] - o["t_send"], 4)} for cid, o in outcomes.items()
             if o["t_reply"] - o["t_send"] > deadline_s + slack_s]
    by_class: Dict[str, int] = {}
    for o in outcomes.values():
        by_class[o["class"]] = by_class.get(o["class"], 0) + 1
    launched = len(set(launched_ids) | set(outcomes))
    return {"launched": launched, "with_outcome": len(outcomes), "lost": lost, "hangs": hangs, "by_class": by_class,
            "classed_fraction": (len(outcomes) / launched) if launched else 0.0}


def file_digests(db: Path) -> Dict[str, str]:
    """sha256 of the store's db, -wal and -shm (`absent` for a file that does not exist): a file a process CREATES is
    a change. Read-only: it opens no SQLite connection."""
    out: Dict[str, str] = {}
    for suffix in ("", "-wal", "-shm"):
        p = Path(str(db) + suffix)
        out[p.name] = hashlib.sha256(p.read_bytes()).hexdigest() if p.exists() else "absent"
    return out


def quiesced_digests(db: Path, tries: int = 20, interval_s: float = 0.05, reader=None) -> Tuple[Dict[str, str], bool]:
    """R6. The 'before' digests of a LIVE owner's store files, read at a quiesced moment: read until two consecutive
    readings agree (bounded by `tries`). -> (the digests, whether they were stable). A file that keeps changing is
    reported as NOT stable, never as a stable value. The wait between reads is a quiescence check, not a trigger."""
    reader = reader or file_digests
    prev = reader(db)
    for _ in range(tries):
        if interval_s:
            time.sleep(interval_s)
        cur = reader(db)
        if cur == prev:
            return cur, True
        prev = cur
    return prev, False


def named_pid_in(text: str) -> Optional[int]:
    """The pid an owner's refusal line names (`... (pid N, ...)` for exit 1, `... held by pid N (role)` for exit 6), or
    None when it names none (`pid unknown`, or a holder file that was absent or unreadable)."""
    # Only the owner's two refusal forms count (G3): a bare `pid N` anywhere (an unrelated crash line) is not a holder.
    m = re.search(r"\(pid (\d+)[,)]|\bheld by pid (\d+)\b", text or "")
    return int(m.group(1) or m.group(2)) if m else None


def read_holder(db: Path) -> Tuple[Optional[int], Optional[str]]:
    """(pid, role) from the store-maintenance lock's holder file (`<db>.maint.lockdir/holder`, `<pid> <role>`), each
    None when the file is absent, empty or malformed. Read-only; it takes no lock."""
    p = Path(str(db) + STORE_MAINT_LOCKDIR_SUFFIX) / STORE_MAINT_HOLDER_NAME
    try:
        words = p.read_text().split()
    except (OSError, UnicodeDecodeError):
        return (None, None)
    pid = int(words[0]) if words and words[0].isascii() and words[0].isdigit() else None
    role = words[1] if len(words) >= 2 and re.fullmatch(r"[A-Za-z0-9_.-]{1,64}", words[1]) else None
    return (pid, role)


def judge_second_owner_attempt(att: Dict[str, Any]) -> Dict[str, Any]:
    """F2. The ROLE-SYMMETRIC oracle for one second-owner attempt inside the restart gap. After the attempt exactly one
    process serves the store; the other exited 1 or 6 and opened nothing. RED only if: two processes serve, the loser
    changed or opened the store, the loser exited another code, or it never exited. FINDINGS (listed, never red):
    exit 1 naming a dead pid (case a), exit 6 on a restart (case b), the second start winning the lock (case c), and a
    refusal that names the loser's own pid. A winner legitimately opens the store, so neither opening nor digests are
    held against it. -> {"reds", "findings", "case"}."""
    label = f"S5 attempt {att['point']}"
    outcome, code = att["outcome"], att.get("exit")
    reds: List[str] = []
    findings: List[str] = []
    case: Optional[str] = None
    if outcome == "not_attempted":
        return {"reds": reds, "findings": findings, "case": case}
    serves = list(att.get("serves") or [])
    if len(serves) >= 2:
        reds.append(f"{label}: two processes serve the store after the attempt ({', '.join(serves)})")
    if outcome == "never_exited":
        reds.append(f"{label}: the second start did not exit and does not serve")
    elif outcome == "exited_other":
        reds.append(f"{label}: the second start exit {code}, expected exit 1 or 6")
    elif outcome == "won":
        findings.append(f"{label}: the second start won the lock (the old owner had released it), so the restart is "
                        "the one refused")
        case = "c"
    elif outcome == "lost":
        if att.get("opened_store"):
            reds.append(f"{label}: the loser opened the store (the open log shows a sqlite3 connect to it) before it "
                        "was refused")
        if att.get("digests_changed"):
            reds.append(f"{label}: the loser changed the store's file digest(s): "
                        f"{', '.join(att['digests_changed'])}")
        pid = att.get("named_pid")
        if code == 1 and pid is None:
            # G1: exit 1 is also what any startup death exits, so an exit 1 whose own text names no holder shows the
            # lock refused nothing. (Exit 6 is exempt, G2: the store-maintenance refusal can print `held by another
            # process (its holder file is absent or unreadable)` or `pid unknown`, so it names no pid legitimately.)
            reds.append(f"{label}: exit 1 without a named holder: the lock did not visibly refuse")
        elif code == 1 and pid == att.get("self_pid"):
            findings.append(f"{label}: the refusal names the loser's own pid {pid}: its holder line was written before "
                            "it held the lock")
        elif code == 1 and pid is not None and att.get("named_pid_alive") is False:
            findings.append(f"{label}: exit 1 naming a dead pid {pid} (a stale holder line)")
            case = "a"
        elif code == 6:
            findings.append(f"{label}: exit 6 where an owner is the holder (the holder line was empty or unreadable "
                            "at the read)")
            case = "b"
    return {"reds": reds, "findings": findings, "case": case}


def observed_cases(attempts: List[Dict[str, Any]]) -> Dict[str, int]:
    """F5. How many attempts of this run were case a (exit 1 naming a dead pid), b (exit 6 on a restart), c (the second
    start won the lock). A clean loser is none of them."""
    out = {"a": 0, "b": 0, "c": 0}
    for att in attempts:
        case = judge_second_owner_attempt(att)["case"]
        if case:
            out[case] += 1
    return out


def s5_missing_points(attempts: List[Dict[str, Any]]) -> List[str]:
    """F1. The required attempt points that the run did not reach, each with its reason. A point that was never
    attempted is missing; a point that is unreachable BECAUSE the owner misbehaved (`defect`) is a red, not a blind
    spot, and is not listed here."""
    by = {a["point"]: a for a in attempts}
    out = []
    for p in S5_POINTS:
        a = by.get(p)
        if a is None:
            out.append(f"second-owner attempt point `{p}` was never attempted")
        elif not a["reached"] and not a.get("defect"):
            out.append(f"second-owner attempt point `{p}` not reached: {a.get('why_not_reached')}")
    return out


def s5_decide(*, pre_fail: List[str], attempts: List[Dict[str, Any]], reds: List[str], acked_fraction: float,
              floor: float) -> Tuple[str, str]:
    """S5's verdict: the observed preconditions AND every required second-owner attempt point must have been
    reached, else BLIND (never PASS); then the one `decide_verdict` precedence."""
    reasons = list(pre_fail) + s5_missing_points(attempts)
    return decide_verdict(
        marker_seen=not reasons, kill_scenario=True, forced_replay=False, o6_comparisons=0,
        acked_fraction=acked_fraction, floor=floor, control=False, reds=reds,
        window_label=("observed preconditions: " + "; ".join(reasons)) if reasons else "observed preconditions")


def format_attempt_table(attempts: List[Dict[str, Any]]) -> List[str]:
    """F5. One row per second-owner attempt (point, exit code, the pid the refusal named, whether it was alive, who
    serves afterwards) and a closing line with the a/b/c counts."""
    def cell(v, yes="yes", no="no"):
        return "-" if v is None else (yes if v else no)
    lines = [f"{'point':<18}{'exit':<6}{'named pid':<12}{'alive':<7}who serves"]
    for a in attempts:
        serves = ", ".join(a.get("serves") or []) or "none"
        pid = "-" if a.get("named_pid") is None else str(a["named_pid"])
        lines.append(f"{a['point']:<18}{('-' if a.get('exit') is None else str(a['exit'])):<6}{pid:<12}"
                     f"{cell(a.get('named_pid_alive')):<7}{serves}   [{a['outcome']}]")
        if not a["reached"]:
            lines.append(f"{'':<18}NOT REACHED: {a.get('why_not_reached')}")
    c = observed_cases(attempts)
    lines.append(f"cases observed in this run: a={c['a']} (exit 1 naming a dead pid), b={c['b']} (exit 6 on a "
                 f"restart), c={c['c']} (the second start won the lock)")
    return lines


def second_owner_reds(label: str, *, exit_code: Optional[int], expected_exit: int, before: Dict[str, str],
                      after: Dict[str, str], skip_files: Tuple[str, ...] = ()) -> List[str]:
    """C2-d. A second owner started against a held store is judged on TWO independent things: its exit code is the
    expected one, AND it left the store's file digests unchanged (it never opened the store). `exit_code` None = it
    did not exit. `skip_files` (R6) names files a LIVE owner may rewrite by itself and that are therefore no witness
    against a second process (the -shm wal-index, which a live connection rewrites on any read)."""
    reds = []
    if exit_code is None:
        reds.append(f"S5 second owner ({label}) did not exit: expected exit {expected_exit} and it kept running")
    elif exit_code != expected_exit:
        reds.append(f"S5 second owner ({label}) exit {exit_code}, expected exit {expected_exit}")
    changed = sorted(k for k in set(before) | set(after) if k not in skip_files and before.get(k) != after.get(k))
    if changed:
        reds.append(f"S5 second owner ({label}) changed the store's file digest(s): {', '.join(changed)} "
                    "(it must never open the store)")
    return reds


def s4_params_step_reds(reply: Optional[Dict[str, Any]], spare_node: str, spare_touches: Dict[str, int]) -> List[str]:
    """C2-c. The same request id with DIFFERENT params must be answered `rejected` with the owner's own code
    (`use_reward_request_id_reused`), and must move nothing. Each wrong answer is its own red; a second effect is O1."""
    reds: List[str] = []
    if reply is None:
        return ["S4 step 2 (same request id, different params): no reply line"]
    cls = reply["class"]
    reason = (reply.get("fields") or {}).get("reason")
    if cls != "rejected" or reason != S4_REFUSAL_CODE:
        if cls == "ok" and not (reply.get("fields") or {}).get("result", {}).get("duplicate"):
            reds.append("O1 S4 step 2 applied a second effect: the same request id with different params was "
                        f"answered ok (expected rejected {S4_REFUSAL_CODE})")
        else:
            reds.append(f"S4 step 2 (same request id, different params) was answered {cls}"
                        + (f" {reason}" if reason else "") + f", expected rejected {S4_REFUSAL_CODE}")
    if spare_touches.get(spare_node, 0):
        reds.append(f"O1 S4 step 2 moved node {spare_node} ({spare_touches[spare_node]} touch(es)): a refused "
                    "request must apply nothing")
    return reds


def s4_race_report(rows: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The outcome rows of the two racing processes, per request id: exactly one `ok` and one `replayed` is the
    clean pair; two `ok` is two effects; no `ok` means nothing applied. A pair OVERLAPPED when the later-sent request
    was sent before the earlier one's reply arrived (the requests really met at the owner): judged on the SEND and
    REPLY times alone, never on the classes, so a defect that answers both `ok` cannot hide the overlap (and so turn
    a red into BLIND). Every request id with two acked replies yields an O6 pair (the earlier-replied `ok` against the
    other), for the same reason: a double apply must show as unequal replies, not as zero comparisons."""
    by_rid: Dict[str, List[Dict[str, Any]]] = {}
    for r in rows:
        by_rid.setdefault(r["request_id"], []).append(r)
    applied_once, double, neither, overlapped = 0, [], [], 0
    o6_pairs = []
    for rid, rs in sorted(by_rid.items()):
        oks = sorted((r for r in rs if r["class"] == "ok"), key=lambda r: r["t_reply"])
        acked = sorted((r for r in rs if r["class"] in ("ok", "replayed")), key=lambda r: r["t_reply"])
        if len(oks) >= 2:
            double.append(rid)
        elif len(oks) == 1:
            applied_once += 1
        else:
            neither.append(rid)
        if oks and len(acked) >= 2:
            other = next(r for r in acked if r is not oks[0])
            o6_pairs.append((oks[0]["fields"]["result"], other["fields"]["result"]))
        by_send = sorted(rs, key=lambda r: r["t_send"])
        if len(by_send) >= 2 and by_send[1]["t_send"] < by_send[0]["t_reply"]:
            overlapped += 1
    return {"pairs": len(by_rid), "applied_once": applied_once, "double_applied": double, "neither_applied": neither,
            "overlapped": overlapped, "o6_pairs": o6_pairs}


def s5_oracle_calls(method: str, rows: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    """The calls O1/O5 judge for an S5 loop client, from its launch stamps and outcome lines. use_reward: every
    launch is a call, acked when its class is ok or replayed. advance_moment_cursor: an applied ack is resolved; an
    unavailable, a timeout, a rejection or a launch with no outcome is unresolved (it may have applied once); a
    `stale`-style `applied: False` answer is a determinate no-op and is left OUT."""
    outcomes = {r["call_id"]: r for r in rows if r.get("class")}
    calls: List[Dict[str, Any]] = []
    for r in rows:
        if r.get("kind") != "launch":
            continue
        o = outcomes.get(r["call_id"])
        if method == "use_reward":
            calls.append({"call_id": r["call_id"], "node_ids": r["node_ids"],
                          "acked": bool(o and o["class"] in ("ok", "replayed"))})
            continue
        res = ((o or {}).get("fields") or {}).get("result") if o else None
        if o and o["class"] in ("ok", "replayed") and isinstance(res, dict):
            if res.get("applied") is True:
                resolved = True
            else:
                continue
        else:
            resolved = False
        calls.append({"call_id": r["call_id"], "person_id": r["person_id"], "from_cursor": r["from_cursor"],
                      "resolved": resolved})
    return calls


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
    """m1 switches off use_reward's ledger lookup and record (M1_EDITS). Its premise is that each text it switches off
    is in the tree exactly once; otherwise the harness stops before anything runs, rather than running a different
    owner under the name m1. Limit: a text check; a second dedupe added beside the ledger is seen only by m1 itself
    staying green."""
    text = (Path(tree) / "engramd_owner.py").read_text()
    for old, _new in M1_EDITS:
        if text.count(old) != 1:
            raise HarnessError(f"m1 premise gone: the tree's use_reward holds {old!r} {text.count(old)} time(s) "
                               "(need exactly 1); the m1 control cannot be built: re-baseline the campaign")


def _apply_edit(target: Path, old: str, new: str, label: str, where: str) -> None:
    text = target.read_text()
    if old == new or text.count(old) != 1:
        raise MutantNotApplied(f"{label}: the old text occurs {text.count(old)} time(s) in {where} "
                               "(need exactly 1, and a different new text); nothing was applied")
    target.write_text(text.replace(old, new))
    assert_text_present(target, new, label)


def build_m1_tree(tree, dest) -> Path:
    """The m1 mutant: a scratch COPY of the tree under test (which may be a deployed tree with no git repository) with
    M1_EDITS applied, each checked like any mutant edit. The tree itself is never written."""
    dest = Path(dest)
    shutil.copytree(tree, dest, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    try:
        for old, new in M1_EDITS:
            _apply_edit(dest / "engramd_owner.py", old, new, "m1", "engramd_owner.py")
    except BaseException:
        shutil.rmtree(dest, ignore_errors=True)
        raise
    return dest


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
            _apply_edit(dest / rel, old, new, label, rel)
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
            # slice 2 (drawn AFTER slice 1's, so slice 1's plan for a seed is unchanged): S5's loop clients each
            # rotate over R nodes of their own, and S3/S4/S6 want spare nodes outside every other set (S4's
            # different-params step, the S6 baseline). Too few candidates: left empty, and the cell that needs them
            # stops with a HarnessError naming the shortfall.
            rest = [c for c in cands if c not in set(plan["nodes"])]
            R = STRESS_S5_NODES_PER_CLIENT
            if len(rest) >= n * R + 3:
                pool = rng.sample(rest, n * R + 3)
                plan["s5_nodes"] = [sorted(pool[c * R:(c + 1) * R]) for c in range(n)]
                plan["spare_nodes"] = sorted(pool[n * R:])
            else:
                plan["s5_nodes"], plan["spare_nodes"] = [], []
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
            plan["spare_people"] = people[n:n + 1]   # the S6 baseline's own person (empty: that cell stops, named)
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
    if plan.get("loop"):
        return _stress_loop_client(plan, sender, log)
    # slice 2: a process that only RETRIES (S3's second process, S4's second racer) is a plan whose first attempt is
    # already `attempt: 2, retry: True`; the in-process RETRY then re-sends as the next attempt
    attempt0 = int(plan.get("attempt", 1))
    retry0 = bool(plan.get("retry", False))
    classes: Dict[str, str] = {}
    seq = 0
    for call in plan["calls"]:
        _reply, entry = call_with_ack(log, client=plan["client"], seq=seq, call_id=call["call_id"], attempt=attempt0,
                                      method=call["method"], params=call["params"],
                                      request_id=call.get("request_id"), send=sender(call), retry=retry0)
        classes[call["call_id"]] = entry["class"]
        seq += 1
    print("PHASE1_DONE", flush=True)
    if sys.stdin.readline().strip() == "RETRY":
        for call in plan["calls"]:
            if classes[call["call_id"]] in ("ok", "replayed"):
                continue
            call_with_ack(log, client=plan["client"], seq=seq, call_id=call["call_id"], attempt=attempt0 + 1,
                          method=call["method"], params=call["params"], request_id=call.get("request_id"),
                          send=sender(call), retry=True)
            seq += 1
    print("DONE", flush=True)
    log.close()
    return 0


def _stress_loop_client(plan: Dict[str, Any], sender, log: "AckLog") -> int:
    """S5's client: it keeps calling, at its own pace, until the harness sends STOP (or its planned calls run out).
    Before each call it appends a `launch` stamp (fsynced) that says what the call is; after it, the ack line. A
    launch with no ack line is a call that never ended (`lost`). The pacing and the back-off after an unanswered call
    are the client's own rhythm: nothing is triggered by a clock. For the cursor the client reads its cursor from the
    owner's answers and advances from there (as the surface hook does), so a call that did not answer is retried
    from the same cursor."""
    stop = threading.Event()

    def watch() -> None:
        for line in sys.stdin:
            if line.strip() == "STOP":
                stop.set()
                return

    threading.Thread(target=watch, daemon=True).start()
    method = plan["method"]
    cursor = plan.get("start_cursor")
    seq = 0
    for call in plan["calls"]:
        if stop.is_set():
            break
        if method == "use_reward":
            launch = {"node_ids": call["node_ids"]}
            call = dict(call)
        else:
            call = dict(call, params={"person_id": plan["person_id"], "from_cursor": cursor})
            launch = {"person_id": plan["person_id"], "from_cursor": cursor}
        log.append({"kind": "launch", "call_id": call["call_id"], "client": plan["client"], "t": time.monotonic(), **launch})
        _reply, entry = call_with_ack(log, client=plan["client"], seq=seq, call_id=call["call_id"], attempt=1,
                                      method=method, params=call["params"], request_id=call.get("request_id"),
                                      send=sender(call))
        seq += 1
        res = entry["fields"].get("result") if entry["class"] in ("ok", "replayed") else None
        if method != "use_reward" and isinstance(res, dict) and isinstance(res.get("cursor"), int):
            cursor = res["cursor"]
        stop.wait(STRESS_S5_PACE_S if entry["class"] in ("ok", "replayed") else STRESS_S5_BACKOFF_S)
    print("PHASE1_DONE", flush=True)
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
             inject_override: Optional[str] = None, procs: Optional[List[Any]] = None,
             label: Optional[str] = None) -> Dict[str, Any]:
    """One scenario on one method, end to end. -> the cell record (verdict included). `label` names a cell that runs a
    scenario's window and floor under its own id (the m1 control runs S2 on a mutant tree)."""
    procs = procs if procs is not None else []
    cell_id = f"{label or scenario}/{method}"
    tag = cell_id.replace("/", "-")
    target, kill_n = STRESS_WINDOWS[(scenario, method)]
    if inject_override:
        target = inject_override
    control = (label or scenario, method) in STRESS_CONTROLS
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

    # S2-unverdicted: the write that committed before the kill applies once, and its retry says it is unverified
    unverdicted = None
    if scenario == "S2-unverdicted" and reading1 is not None:
        for c in flat:
            nid = c["node_ids"][0]
            rows = by_call.get(c["call_id"], [])
            if (_touch_count(before["util"].get(nid), reading1["util"].get(nid)) != 1
                    or any(r["class"] in ("ok", "replayed") for r in rows if r["attempt"] == 1)):
                continue
            for r in [r for r in rows if r["attempt"] == 2][-1:]:
                unverdicted = {"call_id": c["call_id"], "retry_class": r["class"],
                               "reason": r["fields"].get("reason"), "commit": r["fields"].get("commit"),
                               "node_touches": _touch_count(before["util"].get(nid), reading2["util"].get(nid))}
        if unverdicted is not None:
            got = (unverdicted["retry_class"], unverdicted["reason"], unverdicted["commit"])
            if got != S2_UNVERDICTED_WANT:
                reds.append(f"{scenario}: the retry of the write committed before the kill was answered {got}, "
                            f"expected {S2_UNVERDICTED_WANT}")
            if unverdicted["node_touches"] != 1:
                reds.append(f"{scenario}: that write applied {unverdicted['node_touches']} time(s), expected once")

    marker_seen = marker_row is not None
    if overshot:
        reds.append(f"the window ordinal {kill_n} on {target} was overshot (a later marker was already open): "
                    "no kill was made")
    verdict, why = decide_verdict(marker_seen=marker_seen, kill_scenario=True, forced_replay=forced_replay,
                                  o6_comparisons=o6["comparisons"], acked_fraction=acked_fraction, floor=floor,
                                  control=control, reds=reds)
    if scenario == "S2-unverdicted" and marker_seen and unverdicted is None:
        verdict, why = "BLIND", "no retry of the write committed before the kill was observed: nothing was judged"
    not_acked = not_acked_attempts(lines, [c["call_id"] for c in flat])
    why = explain_not_acked(verdict, why, not_acked)
    unacked = {}
    for c in flat:
        if not acked(c["call_id"]):
            cls = (by_call.get(c["call_id"]) or [{"class": "lost"}])[-1]["class"]
            unacked[cls] = unacked.get(cls, 0) + 1
    findings = _diff_states(reading1, idle) if (reading1 is not None and idle is not None) else []
    return {
        "id": cell_id, "scenario": label or scenario, "method": method, "unverdicted": unverdicted, "verdict": verdict, "reasons": [why] + reds if why else reds,
        "control": control, "suppress_retry": suppress_retry, "window": {"target": target, "kill_at_n": kill_n},
        "not_acked": not_acked if verdict in ("BLIND", "NOT A PASS") else [],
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



# --- slice 2: the cell machinery shared by S3..S6 ---------------------------------------------------------


def _spawn_client(python: str, env: Dict[str, str], work: Path, procs: List[Any], idx: int, *, name: str, tree: Path,
                  home: Path, calls: List[Dict[str, Any]], attempt: int = 1, retry: bool = False,
                  loop: Optional[Dict[str, Any]] = None):
    """One client process on its own plan and ack log. -> (the client handle, the ack log path)."""
    ack = work / f"acks-{name}.jsonl"
    body: Dict[str, Any] = {"client": name, "home": str(home), "tree": str(tree), "ack_log": str(ack),
                            "calls": calls, "attempt": attempt, "retry": retry}
    if loop:
        body.update(loop)
        body["loop"] = True
    plan_file = work / f"plan-{name}.json"
    plan_file.write_text(json.dumps(body))
    proc = subprocess.Popen([python, str(Path(__file__).resolve()), "--stress-client", str(plan_file)],
                            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env,
                            cwd=str(work), start_new_session=True)
    procs.append(proc)
    return _StressClient(idx, proc), ack


def _start_injected_owner(sc: Scratch, tree: Path, python: str, env: Dict[str, str], work: Path, target: str,
                          delay: float, marker: Path, procs: List[Any], cell_id: str) -> subprocess.Popen:
    """The stage-profile launcher's --serve-owner with ONE injected delay (and its window marker), pinged before it
    returns. The slice-1 launch, factored for S3, S4 and S6."""
    owner = _launch_injected_owner(sc, tree, python, env, work, target, delay, marker, procs)
    why = _wait_ping(sc, tree, python, env, owner)
    if why is not None:
        raise HarnessError(f"{cell_id}: the injected owner did not serve ({why}): "
                           f"{_tail((sc.root / 'owner.log').read_text(errors='replace'), 300)}")
    return owner


def _launch_injected_owner(sc: Scratch, tree: Path, python: str, env: Dict[str, str], work: Path, target: str,
                           delay: float, marker: Path, procs: List[Any]) -> subprocess.Popen:
    """Spawn the stage-profile owner with ONE injected delay and its window marker and return AT ONCE (S5 observes
    the owner's start-up between the spawn and the first ping)."""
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
    return owner


def _stop_proc(proc: subprocess.Popen, timeout: float = 10.0) -> Optional[int]:
    """SIGTERM, wait, then SIGKILL. -> the exit code."""
    if proc.poll() is None:
        proc.terminate()
        try:
            proc.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            proc.kill()
            proc.wait(timeout=10)
    return proc.returncode


def _acked_class(row: Dict[str, Any]) -> bool:
    return row.get("class") in ("ok", "replayed")


def _outcome_rows(path) -> List[Dict[str, Any]]:
    return [r for r in read_ack_lines(path) if r.get("class")]


def _cursor_resolved(rows: List[Dict[str, Any]]) -> bool:
    """A cursor call is RESOLVED (it advanced the cursor, or was answered as a replay of one that did) when one of its
    rows is `replayed`, or an `ok` whose answer says `applied: True`. A first-attempt `ok` with `applied: False` (the
    compare-and-set found the cursor elsewhere, e.g. after a refused call earlier in the chain) is a determinate
    no-op: it is an answer, not an advance, and counting it as an advance would demand a cursor move that never
    happened."""
    for r in rows:
        if r["class"] == "replayed":
            return True
        res = (r.get("fields") or {}).get("result")
        if r["class"] == "ok" and isinstance(res, dict) and res.get("applied") is True:
            return True
    return False


def _tally(method: str, flat: List[Dict[str, Any]], before: Dict[str, Any], reading: Dict[str, Any], acked_fn,
           by_call: Optional[Dict[str, List[Dict[str, Any]]]] = None):
    if method == "use_reward":
        return oracle_use_reward(before["util"], reading["util"],
                                 [{"call_id": c["call_id"], "node_ids": c["node_ids"], "acked": acked_fn(c["call_id"])}
                                  for c in flat])
    by_call = by_call or {}
    return oracle_cursor(before["cursors"], reading["cursors"],
                         [{"call_id": c["call_id"], "person_id": c["person_id"], "from_cursor": c["from_cursor"],
                           "resolved": _cursor_resolved(by_call.get(c["call_id"], []))} for c in flat])


def _o4_red(label: str, rd: Optional[Dict[str, Any]]) -> Optional[str]:
    if rd is not None and not rd["ok"]:
        return (f"O4 {label}: integrity={rd['integrity_check']} fk={rd['foreign_key_check']} "
                f"fts={rd['fts'].get('status')} fts_id_sets={rd['fts_id_sets'].get('status')} "
                f"vector={rd['vector_mirror'].get('status')}")
    return None


def _orig_use_reward_ack(nid: str, row: Dict[str, Any]) -> Dict[str, Any]:
    """The original ack of a use_reward write nobody read, rebuilt from the committed row (O6)."""
    r = {nid: row}
    return {"status": "ok", "result": {"updated": list(r), "bumped": len(r), "restamped": len(r),
                                       "restamp_error": None, "rows": r, "duplicate": False}}


def _wait_marker(marker: Path, target: str, kill_n: int, marker_wait: float, early_stop):
    """Poll the marker file (a STATE the owner wrote) until the window with ordinal `kill_n` is open, or has been
    overshot, or `early_stop()` says no window can open. -> (marker row, overshot). Never a timer trigger: the
    deadline only bounds how long to look."""
    deadline = time.monotonic() + marker_wait
    row, overshot = None, False
    while time.monotonic() < deadline:
        row, overshot = select_kill_marker(_read_markers(marker), target, kill_n)
        if row is not None or overshot or early_stop():
            break
        time.sleep(0.01)
    return row, overshot


def _cell_common(cell_id: str, scenario: str, method: str, verdict: str, why: str, reds: List[str],
                 *, window: Dict[str, Any], marker: Dict[str, Any], o3: Dict[str, Any], o4: Dict[str, Any],
                 o6: Dict[str, Any], readings: Dict[str, Any], acks: Dict[str, int], lost: Dict[str, int],
                 liveness: Dict[str, Any], planned: int, suppress_retry: bool, extra: Dict[str, Any],
                 not_acked: List[Dict[str, Any]]) -> Dict[str, Any]:
    """The cell record every slice-2 scenario returns (the same keys as slice 1's, so the report and the campaign
    treat it alike). O1 and O5 problems are the reasons that start with `O1 ` / `O5 `."""
    why = explain_not_acked(verdict, why, not_acked)
    cell = {
        "id": cell_id, "scenario": scenario, "method": method, "verdict": verdict,
        "not_acked": not_acked if verdict in ("BLIND", "NOT A PASS") else [],
        "reasons": [why] + reds if why else reds, "control": False, "suppress_retry": suppress_retry,
        "window": window, "marker": marker,
        "o1": {"ok": not any(r.startswith("O1 ") for r in reds), "problems": [r for r in reds if r.startswith("O1 ")]},
        "o3": o3, "o4": o4,
        "o5": {"ok": not any(r.startswith("O5 ") for r in reds), "problems": [r for r in reds if r.startswith("O5 ")]},
        "o6": o6, "readings": readings, "recovery_findings": [], "acks": acks,
        "lost": sum(lost.values()), "lost_by_client": lost, "lost_note": "", "liveness": liveness,
        "clean_stop": True, "planned_calls": planned,
    }
    cell.update(extra)
    return cell


def _unacked_by_class(flat: List[Dict[str, Any]], by_call: Dict[str, List[Dict[str, Any]]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for c in flat:
        rows = by_call.get(c["call_id"], [])
        if not any(_acked_class(r) for r in rows):
            cls = rows[-1]["class"] if rows else "lost"
            out[cls] = out.get(cls, 0) + 1
    return out


def not_acked_attempts(rows: List[Dict[str, Any]], call_ids=()) -> List[Dict[str, Any]]:
    """Every attempt that was not acked (a call a later retry acked keeps its refused attempts), with the owner's
    refusal where there is one. A call of `call_ids` with no outcome line at all is listed as `lost`."""
    out: List[Dict[str, Any]] = []
    answered = set()
    for r in rows:
        if not r.get("class"):
            continue
        answered.add(r["call_id"])
        if _acked_class(r):
            continue
        fields = r.get("fields") or {}
        out.append({"call_id": r["call_id"], "attempt": r.get("attempt"), "class": r["class"],
                    "reason": fields.get("reason"), "detail": fields.get("detail"),
                    "duration_s": round(r["t_reply"] - r["t_send"], 4)})
    out.extend({"call_id": cid, "attempt": None, "class": "lost", "reason": None, "detail": None, "duration_s": None}
               for cid in call_ids if cid not in answered)
    return out


def not_acked_text(items: List[Dict[str, Any]]) -> str:
    """`not_acked_attempts` as one line: per attempt, a count for each class, reason and detail."""
    counts: Dict[Tuple[Any, str, str, str], int] = {}
    for x in items:
        key = (x["attempt"], x["class"], x["reason"] or "", x["detail"] or "")
        counts[key] = counts.get(key, 0) + 1
    per_attempt: Dict[Any, List[str]] = {}
    for (attempt, cls, reason, detail), n in counts.items():
        why = f"{reason}: {detail}" if detail else reason
        per_attempt.setdefault(attempt, []).append(f"{n} x {cls}" + (f" ({why})" if why else ""))
    return "; ".join(("no outcome line" if attempt is None else f"attempt {attempt}") + ": " + ", ".join(parts)
                     for attempt, parts in sorted(per_attempt.items(), key=lambda kv: (kv[0] is None, kv[0] or 0)))


def explain_not_acked(verdict: str, why: str, items: List[Dict[str, Any]]) -> str:
    """A BLIND or NOT A PASS reason with its unacked attempts appended, so the printed summary carries them (the
    report file may not survive the run). Any other verdict, or nothing unacked: `why` unchanged."""
    if verdict not in ("BLIND", "NOT A PASS") or not items:
        return why
    return f"{why}; not acked: {not_acked_text(items)}"


def _count_classes(rows: List[Dict[str, Any]]) -> Dict[str, int]:
    out: Dict[str, int] = {}
    for r in rows:
        out[r["class"]] = out.get(r["class"], 0) + 1
    return out


def _cell_prelude(sc: Scratch, scenario: str, method: str, plan: Dict[str, Any], k: Optional[int] = None):
    """A fresh store, the work dir, and the calls (k: calls per client; default the plan's)."""
    cell_id = f"{scenario}/{method}"
    fresh_run(sc, "stress", False, {}, {})
    db = sc.home / "knowledge.db"
    work = sc.root / "stress" / cell_id.replace("/", "-")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    use_plan = plan if k is None else dict(plan, k=k)
    calls_by_client = build_calls(use_plan, method)
    flat = [c for cs in calls_by_client for c in cs]
    return cell_id, db, work, calls_by_client, flat


# --- S3: the reply is lost, the owner is alive ----------------------------------------------------------


def run_cell_s3(sc: Scratch, tree: Path, python: str, eb, rf: Dict[str, Any], rf_path: Path, method: str,
                plan: Dict[str, Any], *, suppress_retry: bool = False, inject_override: Optional[str] = None,
                procs: Optional[List[Any]] = None, **_unused) -> Dict[str, Any]:
    """S3. ONE client (the victim, c0) is released alone; the harness waits for the owner's window marker (the owner
    has the request, has COMMITTED it and is holding the reply: the client is blocked reading it), then kills the
    victim -- the kill is triggered by the marker, never by a timer. The other clients and a SECOND process that
    re-sends the victim's calls with the SAME request ids are then released; the owner is never restarted. The
    retry must be answered from the owner's dedupe (`replayed`), the write must have taken effect once, and (O6)
    the retry's reply must equal the original ack rebuilt from the committed row."""
    procs = procs if procs is not None else []
    scenario = "S3"
    target, kill_n = STRESS_WINDOWS[(scenario, method)]
    if inject_override:
        target = inject_override
    delay = float(rf.get("s3_delay_s", STRESS_S3_DELAY_S))
    marker_wait = float(rf.get("marker_wait_s", STRESS_MARKER_WAIT_S))
    cell_id, db, work, calls_by_client, _flat = _cell_prelude(sc, scenario, method, plan)
    # the victim is killed with ONE call in flight, so that is the one call it has: its later calls were never sent
    # by anyone, and the retry process re-sends exactly what was in flight (a chain call sent ahead of it would
    # advance the cursor the replay is compared against)
    calls_by_client[0] = calls_by_client[0][:1]
    flat = [c for cs in calls_by_client for c in cs]
    tracked_nodes = sorted({nid for c in flat for nid in c.get("node_ids", [])})
    before = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes, full=False)
    marker = work / "windows.jsonl"
    env = _child_env(sc, tree, python, with_instrument=False)
    owner = _start_injected_owner(sc, tree, python, env, work, target, delay, marker, procs, cell_id)
    clients: List[_StressClient] = []
    ack_paths: Dict[str, Path] = {}
    retry_cl: Optional[_StressClient] = None
    victim_killed, victim_lines, reading_v, owner_alive = False, 0, None, True
    marker_row, overshot = None, False
    try:
        for c, calls in enumerate(calls_by_client):
            cl, ack_paths[f"c{c}"] = _spawn_client(python, env, work, procs, c, name=f"c{c}", tree=tree,
                                                   home=sc.home, calls=calls)
            clients.append(cl)
        if not _wait_all(clients, "READY", 60):
            raise HarnessError(f"{cell_id}: a client process never became ready")
        victim = clients[0]
        victim.send("GO")
        marker_row, overshot = _wait_marker(marker, target, kill_n, marker_wait,
                                            lambda: victim.reached("PHASE1_DONE"))
        if marker_row is not None:
            victim.proc.kill()
            victim.proc.wait(timeout=10)
            victim_killed = True
            victim_lines = len(_outcome_rows(ack_paths["c0"]))
            reading_v = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes, full=False)
        for cl in clients[1:]:
            cl.send("GO")
        if victim_killed and not suppress_retry:
            retry_cl, ack_paths["c0r"] = _spawn_client(python, env, work, procs, len(clients), name="c0r", tree=tree,
                                                       home=sc.home, calls=calls_by_client[0], attempt=2, retry=True)
            if not _wait_all([retry_cl], "READY", 60):
                raise HarnessError(f"{cell_id}: the retry process never became ready")
            retry_cl.send("GO")
        live = clients[1:] + ([retry_cl] if retry_cl is not None else []) + ([] if victim_killed else [victim])
        if not _wait_all(live, "PHASE1_DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a client neither finished its calls nor exited")
        for cl in live:
            cl.send("RETRY" if victim_killed or cl is not victim else "STOP")
        if not _wait_all(live, "DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a client neither finished its retries nor exited")
        owner_alive = owner.poll() is None
        _stop_proc(owner)
        reading2 = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes)
    finally:
        for cl in clients + ([retry_cl] if retry_cl is not None else []):
            cl.stop()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)

    rows_by_client = {name: _outcome_rows(p) for name, p in ack_paths.items()}
    lines = [r for rs in rows_by_client.values() for r in rs]
    by_call: Dict[str, List[Dict[str, Any]]] = {}
    for r in lines:
        by_call.setdefault(r["call_id"], []).append(r)

    def acked(cid: str) -> bool:
        return any(_acked_class(r) for r in by_call.get(cid, []))

    planned = {f"c{c}": len(cs) for c, cs in enumerate(calls_by_client) if not (c == 0 and victim_killed)}
    lost = lost_report(planned, ack_paths)
    if "c0r" in ack_paths:
        lost.update(lost_report({"c0r": len(calls_by_client[0])}, {"c0r": ack_paths["c0r"]}, attempt=2))
    acked_fraction = sum(1 for c in flat if acked(c["call_id"])) / max(1, len(flat))
    floor = read_floor(rf_path, scenario)
    reds: List[str] = []
    out = _tally(method, flat, before, reading2, acked, by_call)
    reds.extend("O1 after_restart: " + p for p in out["o1"])
    reds.extend("O5 after_restart: " + p for p in out["o5"])
    red4 = _o4_red("final", reading2)
    if red4:
        reds.append(red4)
    if victim_killed and victim_lines:
        reds.append("S3 the victim had already been answered when it was killed (the reply beat the kill): the "
                    "client was not killed after its send and before its reply")
    if not owner_alive:
        reds.append("S3: the owner died during the cell (it must stay alive: the retry replays with no restart)")

    o6: Dict[str, Any] = {"comparisons": 0, "equal": 0, "mismatches": [],
                          "kind": "bytes" if method == "use_reward" else "cursor"}
    if reading_v is not None and "c0r" in rows_by_client:
        retry_rows = [r for r in rows_by_client["c0r"] if _acked_class(r)]
        for c in calls_by_client[0]:
            rr = [r for r in retry_rows if r["call_id"] == c["call_id"]]
            if not rr:
                continue
            if method == "use_reward":
                nid = c["node_ids"][0]
                if _touch_count(before["util"].get(nid), reading_v["util"].get(nid)) != 1:
                    continue   # the victim's call did not commit: this retry is a fresh apply, not a replay
                original = _orig_use_reward_ack(nid, reading_v["rows"][nid])
                cmp_ = o6_compare(method, original, {"status": "ok", "result": rr[0]["fields"]["result"]})
            else:
                if reading_v["cursors"].get(c["person_id"], 0) < c["from_cursor"] + 1:
                    continue
                original = {"applied": True, "cursor": c["from_cursor"] + 1, "reason": None}
                cmp_ = o6_compare(method, original, rr[0]["fields"]["result"])
            if rr[0]["class"] != "replayed":
                reds.append(f"S3 the retry of {c['call_id']} was answered {rr[0]['class']}, expected replayed (the "
                            "owner's dedupe, or the compare-and-set's stale answer)")
            o6["comparisons"] += 1
            if cmp_["equal"]:
                o6["equal"] += 1
            else:
                o6["mismatches"].append({"call_id": c["call_id"], "kind": cmp_["kind"], "detail": cmp_["detail"]})
        if o6["mismatches"]:
            reds.append(f"O6 {len(o6['mismatches'])} replayed ack(s) differ from the original "
                        f"({o6['mismatches'][0]['call_id']})")
    verdict, why = decide_verdict(marker_seen=marker_row is not None, kill_scenario=True, forced_replay=True,
                                  o6_comparisons=o6["comparisons"], acked_fraction=acked_fraction, floor=floor,
                                  control=False, reds=reds)
    retry_class = ("replayed (the owner's dedupe: duplicate=True)" if method == "use_reward" else
                   "replayed (the compare-and-set's stale answer to a retry of the same from_cursor)")
    return _cell_common(
        cell_id, scenario, method, verdict, why, reds,
        window={"target": target, "kill_at_n": kill_n},
        marker={"required": True, "seen": marker_row is not None, "row": marker_row, "killed": False,
                "what": "the owner's window marker after the victim's write committed (the victim is killed on it)"},
        o3={"unacked_by_class": _unacked_by_class(flat, by_call), "present_unacked": out.get("present_unacked", 0)},
        o4={"reading1": None, "reading2": _o4_view(reading2)}, o6=o6,
        readings={"after_victim_kill": {"taken": reading_v is not None},
                  "after_restart": {"touches_total": out["touches_total"]}},
        acks=_count_classes(lines), lost=lost,
        liveness={"acked_fraction": round(acked_fraction, 4), "floor": floor, "basis": "acked"}, planned=len(flat),
        suppress_retry=suppress_retry,
        extra={"s3": {"victim_killed_after_send": victim_killed, "victim_ack_lines": victim_lines,
                      "owner_restarts": 0, "owner_alive_to_the_end": owner_alive,
                      "retry_process": retry_cl is not None, "retry_classification": retry_class,
                      "overshot": overshot, "note": "the delay sits in the op's `_*_execute`, which returns after "
                      "COMMIT inside the owner's write lock; the victim is blocked reading the reply"}},
        not_acked=not_acked_attempts(lines, [c["call_id"] for c in flat]))


# --- S4: the same request raced ---------------------------------------------------------------------------


def run_cell_s4(sc: Scratch, tree: Path, python: str, eb, rf: Dict[str, Any], rf_path: Path, method: str,
                plan: Dict[str, Any], *, inject_override: Optional[str] = None, procs: Optional[List[Any]] = None,
                **_unused) -> Dict[str, Any]:
    """S4 (use_reward only: it has a request id). TWO processes, ra and rb, are released together with the SAME
    calls (method, request id, params). Per request id exactly one is acked `ok` and the other `replayed` (it waited
    on the owner's writer lock behind the winner and was answered from the dedupe); never two effects. The owner
    holds the lock for the injected delay after the winner's commit, so the loser's request is queued behind it; the
    cell needs the marker AND at least one pair whose loser was sent before the winner's reply (the race really met
    at the owner), else it is BLIND. Then a third process re-sends the first request id with DIFFERENT params: the
    owner must refuse with `use_reward_request_id_reused` and move nothing."""
    if method != "use_reward":
        raise HarnessError(f"S4/{method}: not applicable (no request id); the run must not ask for this cell")
    procs = procs if procs is not None else []
    scenario = "S4"
    target, kill_n = STRESS_WINDOWS[(scenario, method)]
    if inject_override:
        target = inject_override
    delay = float(rf["delay_s"])
    marker_wait = float(rf.get("marker_wait_s", STRESS_MARKER_WAIT_S))
    cell_id, db, work, calls_by_client, flat_all = _cell_prelude(sc, scenario, method, plan)
    if not plan.get("spare_nodes"):
        raise HarnessError(f"{cell_id}: the store holds too few spare nodes for the different-params step")
    spare = plan["spare_nodes"][0]
    base_calls = calls_by_client[0]
    tracked_nodes = sorted({nid for c in base_calls for nid in c["node_ids"]} | {spare})
    before = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes, full=False)
    marker = work / "windows.jsonl"
    env = _child_env(sc, tree, python, with_instrument=False)
    owner = _start_injected_owner(sc, tree, python, env, work, target, delay, marker, procs, cell_id)
    clients: List[_StressClient] = []
    ack_paths: Dict[str, Path] = {}
    racer_calls: Dict[str, List[Dict[str, Any]]] = {}
    try:
        for i, name in enumerate(("ra", "rb")):
            racer_calls[name] = [dict(c, call_id=f"{name}-j{j}") for j, c in enumerate(base_calls)]
            cl, ack_paths[name] = _spawn_client(python, env, work, procs, i, name=name, tree=tree, home=sc.home,
                                                calls=racer_calls[name])
            clients.append(cl)
        if not _wait_all(clients, "READY", 60):
            raise HarnessError(f"{cell_id}: a client process never became ready")
        for cl in clients:                       # released together
            cl.send("GO")
        if not _wait_all(clients, "PHASE1_DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a racer neither finished its calls nor exited")
        for cl in clients:
            cl.send("RETRY")                     # a call that was not acked (a refusal) is re-sent with its id
        if not _wait_all(clients, "DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a racer neither finished its retries nor exited")
        # step 2: the SAME request id as call 0, DIFFERENT params (another node)
        first = base_calls[0]
        z_call = {"call_id": "rz-j0", "method": method, "request_id": first["request_id"], "node_ids": [spare],
                  "params": {"node_ids": [spare], "action": "mention", "request_id": first["request_id"]}}
        zc, ack_paths["rz"] = _spawn_client(python, env, work, procs, 2, name="rz", tree=tree, home=sc.home,
                                            calls=[z_call])
        clients.append(zc)
        if not _wait_all([zc], "READY", 60):
            raise HarnessError(f"{cell_id}: the step-2 process never became ready")
        zc.send("GO")
        if not _wait_all([zc], "PHASE1_DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: the step-2 process neither finished nor exited")
        zc.send("STOP")
        if not _wait_all([zc], "DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: the step-2 process did not exit")
        marker_rows = [r for r in _read_markers(marker) if r.get("target") == target]
        owner_alive = owner.poll() is None
        _stop_proc(owner)
        reading2 = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes)
    finally:
        for cl in clients:
            cl.stop()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)

    rows_by_client = {name: _outcome_rows(p) for name, p in ack_paths.items()}
    race_rows = [r for name in ("ra", "rb") for r in rows_by_client[name]]
    race = s4_race_report(race_rows)
    by_call: Dict[str, List[Dict[str, Any]]] = {}
    for r in race_rows:
        by_call.setdefault(r["call_id"], []).append(r)
    flat = [c for name in ("ra", "rb") for c in racer_calls[name]]
    acked_fraction = sum(1 for c in flat if any(_acked_class(r) for r in by_call.get(c["call_id"], []))) / max(1, len(flat))
    floor = read_floor(rf_path, scenario)
    reds: List[str] = []
    # O1: every planned request id took effect exactly once, whichever racer's reply was the ack
    rid_acked = {c["request_id"]: any(_acked_class(r) for r in race_rows if r["request_id"] == c["request_id"])
                 for c in base_calls}
    oracle_calls = [{"call_id": c["call_id"], "node_ids": c["node_ids"], "acked": rid_acked[c["request_id"]]}
                    for c in base_calls]
    out = oracle_use_reward(before["util"], reading2["util"], oracle_calls)
    reds.extend("O1 after_restart: " + p for p in out["o1"])
    reds.extend("O5 after_restart: " + p for p in out["o5"])
    if race["double_applied"]:
        reds.append(f"O1 S4: request id(s) {', '.join(race['double_applied'])} were acked `ok` by BOTH processes "
                    "(two effects acked)")
    if race["neither_applied"]:
        reds.append(f"S4: no process was acked `ok` for request id(s) {', '.join(race['neither_applied'])}")
    red4 = _o4_red("final", reading2)
    if red4:
        reds.append(red4)
    if not owner_alive:
        reds.append("S4: the owner died during the cell")
    z_rows = [r for r in rows_by_client["rz"] if r["call_id"] == "rz-j0"]
    spare_touches = _touch_count(before["util"].get(spare), reading2["util"].get(spare)) or 0
    reds.extend(s4_params_step_reds(z_rows[-1] if z_rows else None, spare, {spare: spare_touches}))
    o6: Dict[str, Any] = {"comparisons": 0, "equal": 0, "mismatches": [], "kind": "bytes"}
    for win, rep in race["o6_pairs"]:
        cmp_ = o6_compare(method, {"status": "ok", "result": win}, {"status": "ok", "result": rep})
        o6["comparisons"] += 1
        if cmp_["equal"]:
            o6["equal"] += 1
        else:
            o6["mismatches"].append({"kind": cmp_["kind"], "detail": cmp_["detail"]})
    if o6["mismatches"]:
        reds.append(f"O6 {len(o6['mismatches'])} replayed ack(s) differ from the original")
    lost = lost_report({n: (len(racer_calls[n]) if n != "rz" else 1) for n in ("ra", "rb", "rz")}, ack_paths)
    window_ok = bool(marker_rows) and race["overlapped"] >= 1
    verdict, why = decide_verdict(
        marker_seen=window_ok, kill_scenario=True, forced_replay=True, o6_comparisons=o6["comparisons"],
        acked_fraction=acked_fraction, floor=floor, control=False, reds=reds,
        window_label="the injected delay's marker, and a pair whose loser was sent before the winner's reply: "
                     "the two requests never met at the owner")
    z_class = z_rows[-1] if z_rows else None
    return _cell_common(
        cell_id, scenario, method, verdict, why, reds,
        window={"target": target, "kill_at_n": kill_n},
        marker={"required": True, "seen": window_ok, "row": marker_rows[0] if marker_rows else None, "killed": False,
                "what": "the owner's window marker after the winner's commit, and an overlapping pair "
                        "(the loser sent before the winner's reply arrived)"},
        o3={"unacked_by_class": _unacked_by_class(flat, by_call), "present_unacked": out.get("present_unacked", 0)},
        o4={"reading1": None, "reading2": _o4_view(reading2)}, o6=o6,
        readings={"after_restart": {"touches_total": out["touches_total"]}},
        acks=_count_classes([r for rs in rows_by_client.values() for r in rs]), lost=lost,
        liveness={"acked_fraction": round(acked_fraction, 4), "floor": floor, "basis": "acked"}, planned=len(flat),
        suppress_retry=False,
        extra={"s4": {"race": {k: v for k, v in race.items() if k != "o6_pairs"},
                      "params_step": {"class": z_class["class"] if z_class else None,
                                      "reason": (z_class["fields"].get("reason") if z_class else None),
                                      "spare_node_touches": spare_touches},
                      "expected_refusal_code": S4_REFUSAL_CODE}},
        not_acked=not_acked_attempts(race_rows, [c["call_id"] for c in flat]))


# --- S5: restart under traffic ----------------------------------------------------------------------------

_LOCK_HOLDER_PY = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import engram_core as ec\n"
    "fd = ec.acquire_store_maint_lock(sys.argv[2], 'stress-repair')\n"
    "print('LOCKED', flush=True)\n"
    "sys.stdin.readline()\n"
)


# A second owner START, pre-warmed: the process has imported the owner module and waits on stdin, so that when the
# harness's observed state arrives (GO) the start() that follows is a few milliseconds from its lock attempt, not a
# cold interpreter's second or two. It runs the owner's own `main([])` (the same entry `engramd_owner.py` runs), and
# its file name carries the owner's argv marker (engramd_owner), which the pidfile liveness check looks for.
_WARM_OWNER_PY = (
    "import sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import engramd_owner as eo\n"
    "print('WARM', flush=True)\n"
    "sys.stdin.readline()\n"
    "sys.exit(eo.main([]))\n"
)


def socket_accepts(path) -> bool:
    """True when something accepts a connection on the unix socket at `path` (an owner that has bound and listens).
    A stale socket file left by a SIGKILLed owner refuses, so it reads False. Sends nothing."""
    s = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
    s.settimeout(0.5)
    try:
        s.connect(str(path))
        return True
    except OSError:
        return False
    finally:
        s.close()


def pid_alive(pid: int, known: Dict[int, subprocess.Popen]) -> bool:
    """Whether `pid` is a live process. A child of this harness is asked through its own handle (an exited, unreaped
    child still answers a bare signal 0)."""
    p = known.get(pid)
    if p is not None:
        return p.poll() is None
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


class SecondOwner:
    """One pre-warmed second owner start for an S5 attempt point (see `_WARM_OWNER_PY`). `go()` lets its `start()`
    run. Its refusal line goes to `err_log`; the instrument logs every sqlite3 connect to the store into `open_log`, so
    whether it opened the store is read from a file, not inferred from an exit code."""

    def __init__(self, sc: Scratch, tree: Path, python: str, work: Path, point: str, procs: List[Any]):
        self.point = point
        self.socket_path = Path(sc.home) / "run" / "engramd.sock"    # engramd_client.socket_path_for_home
        self.pid_path = Path(sc.home) / "engramd.pid"                 # engramd_client.pid_path_for_home
        sc.instr.mkdir(parents=True, exist_ok=True)
        (sc.instr / "sitecustomize.py").write_text(INSTRUMENT_SRC)
        env = _child_env(sc, tree, python, with_instrument=True)
        self.open_log = work / f"opens-{point}.log"
        self.err_log = work / f"second-{point}.log"
        env["BATCHA_OPEN_LOG"] = str(self.open_log)
        launcher = work / "warm-engramd_owner.py"
        launcher.write_text(_WARM_OWNER_PY)
        errf = open(self.err_log, "wb")
        try:
            self.proc = subprocess.Popen([python, str(launcher), str(tree)], stdin=subprocess.PIPE,
                                         stdout=subprocess.PIPE, stderr=errf, env=env, start_new_session=True,
                                         close_fds=True)
        finally:
            errf.close()
        procs.append(self.proc)
        ready, _w, _x = select.select([self.proc.stdout], [], [], 60)
        if not ready or self.proc.stdout.readline().strip() != b"WARM":
            self.proc.kill()
            raise HarnessError(f"S5 second owner for point {point} could not be pre-warmed")

    def go(self) -> None:
        try:
            self.proc.stdin.write(b"\n")
            self.proc.stdin.flush()
            self.proc.stdin.close()
        except (OSError, ValueError):
            pass

    def opened_store(self) -> bool:
        try:
            return any(ln.startswith("open ") for ln in self.open_log.read_text().splitlines())
        except OSError:
            return False

    def refusal_text(self) -> str:
        try:
            return self.err_log.read_text(errors="replace")
        except OSError:
            return ""

    def serving(self) -> bool:
        """It serves when it is alive and the owner's pidfile (written after the socket listens) names it."""
        if self.proc.poll() is not None:
            return False
        try:
            return int(self.pid_path.read_text().strip()) == self.proc.pid
        except (OSError, ValueError):
            return False


def resolve_second_owner(sec: SecondOwner, wait_s: float, known: Dict[int, subprocess.Popen]) -> Dict[str, Any]:
    """Wait for a second start to END: it exits (`lost`: exit 1 or 6; `exited_other` any other code), or it is seen
    serving (`won`), or `wait_s` passes with neither (`never_exited`, killed). Observed states only. The pid its
    refusal named, and whether that pid was alive, are read at the moment the exit is seen."""
    deadline = time.monotonic() + wait_s
    while True:
        rc = sec.proc.poll()
        if rc is not None:
            text = sec.refusal_text()
            pid = named_pid_in(text)
            return {"outcome": "lost" if rc in (1, STRESS_EXIT_STORE_MAINTENANCE) else "exited_other", "exit": rc,
                    "named_pid": pid, "named_pid_alive": (pid_alive(pid, known) if pid is not None else None),
                    "text": text}
        if sec.serving():
            return {"outcome": "won", "exit": None, "named_pid": None, "named_pid_alive": None, "text": ""}
        if time.monotonic() > deadline:
            sec.proc.kill()
            sec.proc.wait(timeout=10)
            return {"outcome": "never_exited", "exit": None, "named_pid": None, "named_pid_alive": None,
                    "text": sec.refusal_text()}
        time.sleep(0.02)


def _hold_maint_lock(python: str, tree: Path, env: Dict[str, str], db: Path, procs: List[Any]) -> subprocess.Popen:
    """A stand-in for an offline repair tool: a child process that takes the store-maintenance lock under a
    NON-owner role and holds it until its stdin closes. -> the child, after it printed LOCKED."""
    proc = subprocess.Popen([python, "-c", _LOCK_HOLDER_PY, str(tree), str(db)], stdin=subprocess.PIPE,
                            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, env=env, start_new_session=True)
    procs.append(proc)
    ready, _w, _x = select.select([proc.stdout], [], [], 30)
    if not ready or proc.stdout.readline().strip() != b"LOCKED":
        proc.kill()
        raise HarnessError("the stand-in repair process could not take the store-maintenance lock")
    return proc


def _release_maint_lock(proc: subprocess.Popen) -> None:
    try:
        proc.stdin.close()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)


def _run_second_owner(python: str, tree: Path, env: Dict[str, str], log_path: Path, procs: List[Any],
                      wait_s: float = 10.0) -> Optional[int]:
    """Start another owner process on the same home and wait for it to exit. -> its exit code, or None when it was
    still running after `wait_s` (it is killed)."""
    logf = open(log_path, "ab")
    try:
        proc = subprocess.Popen([python, str(Path(tree) / "engramd_owner.py")], stdin=subprocess.DEVNULL, stdout=logf,
                                stderr=logf, env=env, start_new_session=True, close_fds=True)
    finally:
        logf.close()
    procs.append(proc)
    try:
        return proc.wait(timeout=wait_s)
    except subprocess.TimeoutExpired:
        proc.kill()
        proc.wait(timeout=10)
        return None


def _copy_store(db: Path, dest: Path) -> int:
    """Copy the store's three files straight after a stop (SQLite's own WAL recovery then runs on the COPY). -> the
    bytes of the -wal that was copied (0 when there is none)."""
    dest.mkdir(parents=True, exist_ok=True)
    for suffix in ("", "-wal", "-shm"):
        src = Path(str(db) + suffix)
        if src.exists():
            shutil.copy2(src, dest / ("knowledge.db" + suffix))
    wal = dest / "knowledge.db-wal"
    return wal.stat().st_size if wal.exists() else 0


def _rows_until(rows: List[Dict[str, Any]], t: float) -> List[Dict[str, Any]]:
    """The launch stamps made by `t` and the outcome lines replied by `t`: what the ack logs said at that moment."""
    out = []
    for r in rows:
        if r.get("kind") == "launch":
            if r["t"] <= t:
                out.append(r)
        elif r.get("class") and r["t_reply"] <= t:
            out.append(r)
    return out


def run_cell_s5(sc: Scratch, tree: Path, python: str, eb, rf: Dict[str, Any], rf_path: Path, method: str,
                plan: Dict[str, Any], *, procs: Optional[List[Any]] = None, **_unused) -> Dict[str, Any]:
    """S5. N loop clients run against one owner while it is SIGTERMed and restarted, then SIGKILLed and restarted. The
    design's S5 row ("a second owner start inside the window") is THREE attempts, each by a pre-warmed second owner
    start (`SecondOwner`) released on an OBSERVED state, never a clock: (1) `after_sigterm`, once the SIGTERMed owner
    has written its own cleanup marker (its store connections closed, the maintenance lock still held: the second start
    must lose; the first owner of the cell runs under the stage-profile launcher with a delay on that cleanup call,
    S5_CLEANUP_TARGET, because a plain owner's cleanup is over before a second start can reach the lock);
    (2) `after_exit`, after the SIGKILLed
    owner has exited and before the harness restarts it (nobody holds the lock, so the second start normally WINS and
    the harness's restart is refused); (3) `after_lock_taken`, after the restarted owner's holder line names it and
    before its socket accepts (the second start must lose). Each is judged by the role-symmetric oracle
    `judge_second_owner_attempt` (exactly one process serves; the loser exits 1 or 6 and opens nothing); a refusal
    naming a dead pid, an exit 6 on a restart and a win are FINDINGS, recorded, never reds. A required point that was
    not reached makes the cell BLIND (`s5_decide`). Two SIBLING cells stay, each labelled as its own scenario: an
    offline repair (a stand-in holding the lock under a non-owner role: exit 6, store files unchanged) and a settled
    live owner with the clients stopped (exit exactly 1; the -shm is not a witness against a live owner, R6). Every
    phase is entered on an OBSERVED state (clients acked; every client saw a failure; every client acked after the
    restart). The store is copied straight after each stop and read (O4, O1, O5); the final reading follows a clean
    stop."""
    procs = procs if procs is not None else []
    scenario = "S5"
    n, M = int(rf["n"]), int(rf.get("s5_calls", STRESS_S5_CALLS))
    R = STRESS_S5_NODES_PER_CLIENT
    cell_id = f"{scenario}/{method}"
    fresh_run(sc, "stress", False, {}, {})
    db = sc.home / "knowledge.db"
    work = sc.root / "stress" / cell_id.replace("/", "-")
    shutil.rmtree(work, ignore_errors=True)
    work.mkdir(parents=True)
    rng = random.Random(int(rf["seed"]) * 7919 + 5)
    loops: List[Dict[str, Any]] = []
    call_lists: List[List[Dict[str, Any]]] = []
    tracked_nodes: List[str] = []
    for c in range(n):
        calls = []
        for i in range(M):
            call: Dict[str, Any] = {"call_id": f"c{c}-j{i}", "method": method}
            if method == "use_reward":
                if not plan.get("s5_nodes"):
                    raise HarnessError(f"{cell_id}: the store holds too few nodes for the S5 loop clients")
                node = plan["s5_nodes"][c][i % R]
                rid = str(uuid.UUID(int=rng.getrandbits(128), version=4))
                call.update(request_id=rid, node_ids=[node],
                            params={"node_ids": [node], "action": "mention", "request_id": rid})
            else:
                call.update(request_id=None)
            calls.append(call)
        call_lists.append(calls)
        if method == "use_reward":
            loops.append({"method": method})
            tracked_nodes.extend(plan["s5_nodes"][c])
        else:
            pid, c0 = plan["people"][c]
            loops.append({"method": method, "person_id": pid, "start_cursor": c0})
    before = take_reading(db, eb, readonly=True, tracked_nodes=sorted(set(tracked_nodes)), full=False)
    env = _child_env(sc, tree, python, with_instrument=False)
    deadline_s = STRESS_CLIENT_DEADLINE_S
    slack = STRESS_HANG_SLACK_S
    phase_wait = float(rf.get("s5_phase_wait_s", STRESS_S5_PHASE_WAIT_S))
    term_wait = float(rf.get("s5_term_wait_s", STRESS_S5_TERM_WAIT_S))
    attempt_wait = float(rf.get("s5_attempt_wait_s", STRESS_S5_ATTEMPT_WAIT_S))
    owner_log = sc.root / "owner.log"
    pre_fail: List[str] = []
    reds: List[str] = []
    variants: Dict[str, Any] = {}
    reconnected: Dict[str, bool] = {}
    clients: List[_StressClient] = []
    ack_paths: Dict[str, Path] = {}
    owners: List[ScratchOwner] = []
    secs: Dict[str, SecondOwner] = {}
    attempts: List[Dict[str, Any]] = []
    labelled: Dict[str, subprocess.Popen] = {}     # every owner process of the cell, by role

    def known_pids() -> Dict[int, subprocess.Popen]:
        return {p.pid: p for p in list(labelled.values()) + [s.proc for s in secs.values()]}

    def serving_now() -> List[str]:
        return [lab for lab, p in labelled.items() if p.poll() is None]

    def record_attempt(point: str, sec: SecondOwner, res: Optional[Dict[str, Any]], *, reached: bool,
                       why: Optional[str] = None, defect: bool = False,
                       serves: Optional[List[str]] = None) -> Dict[str, Any]:
        """One attempt's observation, taken NOW (after the attempt resolved, before the harness acts on it). `res` None
        = the second start was never released (its point was not reached). `serves`: the owner processes that were up
        when the attempt ended, when the caller sampled them earlier than this call."""
        if res is not None:
            labelled[f"second:{point}"] = sec.proc
        res = res or {"outcome": "not_attempted", "exit": None, "named_pid": None, "named_pid_alive": None, "text": ""}
        att = {"point": point, "text": S5_POINT_TEXT[point], "reached": reached, "why_not_reached": why,
               "defect": defect, "outcome": res["outcome"], "exit": res["exit"], "named_pid": res["named_pid"],
               "named_pid_alive": res["named_pid_alive"], "self_pid": sec.proc.pid,
               "serves": serves if serves is not None else serving_now(),
               "opened_store": sec.opened_store(), "digests_changed": [],
               "digests": "not compared inside the gap: an owner that is up, starting or stopping rewrites the store "
                          "files by itself; the witness that the loser opened nothing is the open log",
               "refusal": res["text"][-300:].strip(), "holder_after": read_holder(db)}
        attempts.append(att)
        return att

    def all_rows() -> List[Dict[str, Any]]:
        return [r for p in ack_paths.values() for r in read_ack_lines(p)]

    def per_client_rows() -> List[List[Dict[str, Any]]]:
        return [read_ack_lines(ack_paths[f"c{c}"]) for c in range(n)]

    def every_client(pred) -> bool:
        return all(pred(rs) for rs in per_client_rows())

    def acks_since(t: float, k: int):
        return lambda rs: sum(1 for r in rs if _acked_class(r) and r["t_send"] > t) >= k

    def fails_since(t: float):
        return lambda rs: any(r.get("class") and not _acked_class(r) and r["t_send"] > t for r in rs)

    def wait_for(pred, timeout: float) -> bool:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            if pred():
                return True
            time.sleep(0.02)
        return pred()

    def start_owner() -> ScratchOwner:
        o = ScratchOwner(sc, tree, python)
        owners.append(o)
        procs.append(o)
        if not o.start():
            raise HarnessError(f"{cell_id}: the owner did not (re)start: {o.reason}")
        return o

    stop_reading: Dict[str, Dict[str, Any]] = {}

    def stopped_reading(label: str) -> None:
        wal = _copy_store(db, work / label)
        tc = time.monotonic()    # compared with the clients' monotonic row stamps (G6)
        rd = take_reading(work / label / "knowledge.db", eb, readonly=False, tracked_nodes=sorted(set(tracked_nodes)))
        stop_reading[label] = {"reading": rd, "wal_bytes": wal, "t": tc}

    marker = work / "windows.jsonl"
    cleanup_target = str(rf.get("s5_cleanup_target", S5_CLEANUP_TARGET))
    cleanup_delay = float(rf.get("s5_cleanup_delay_s", STRESS_S5_CLEANUP_DELAY_S))
    restart_target = str(rf.get("s5_restart_target", S5_RESTART_TARGET))
    restart_delay = float(rf.get("s5_restart_delay_s", STRESS_S5_RESTART_DELAY_S))
    try:
        # the FIRST owner runs under the stage-profile launcher with the cleanup delay (see S5_CLEANUP_TARGET)
        a = ScratchOwner(sc, tree, python)
        a.proc = _start_injected_owner(sc, tree, python, env, work, cleanup_target, cleanup_delay, marker, procs,
                                       cell_id)
        owners.append(a)
        labelled["old"] = a.proc
        for point in S5_POINTS:     # pre-warmed now, released later on an observed state
            secs[point] = SecondOwner(sc, tree, python, work, point, procs)
        for c in range(n):
            cl, ack_paths[f"c{c}"] = _spawn_client(python, env, work, procs, c, name=f"c{c}", tree=tree, home=sc.home,
                                                   calls=call_lists[c], loop=loops[c])
            clients.append(cl)
        if not _wait_all(clients, "READY", 60):
            raise HarnessError(f"{cell_id}: a client process never became ready")
        for cl in clients:
            cl.send("GO")
        if not wait_for(lambda: every_client(acks_since(0.0, 2)), phase_wait):
            pre_fail.append("traffic was never established (every client acked at least twice)")
        # (1) SIGTERM; point `after_sigterm`: the second start is released the moment the signal is sent, while the
        # old owner is still cleaning up, and is waited for before the old owner is (it must lose: the old owner
        # still holds the lock when it tries)
        t_term = time.monotonic()
        a.proc.send_signal(signal.SIGTERM)
        sec = secs["after_sigterm"]
        wait_for(lambda: select_kill_marker(_read_markers(marker), cleanup_target, 1)[0] is not None
                 or a.proc.poll() is not None, phase_wait)
        in_cleanup = select_kill_marker(_read_markers(marker), cleanup_target, 1)[0] is not None
        res, alive_then = None, []
        if in_cleanup:      # the old owner closed its connections and still holds the lock (its own marker)
            sec.go()
            res = resolve_second_owner(sec, attempt_wait, known_pids())
            labelled["second:after_sigterm"] = sec.proc
            alive_then = serving_now()      # who is up at the moment the attempt ended, BEFORE the old owner is waited for
        try:
            term_exit = a.proc.wait(timeout=term_wait)
        except subprocess.TimeoutExpired:
            a.proc.kill()
            term_exit = a.proc.wait(timeout=10)
            reds.append(f"S5 the SIGTERMed owner did not exit within {term_wait:g} s")
        if res is None:
            record_attempt("after_sigterm", sec, None, reached=False,
                           why="the old owner's cleanup marker (its store connections closed, the lock still held) "
                               f"never appeared within {phase_wait:g}s of the SIGTERM")
        elif res["outcome"] == "won" and "old" not in alive_then:
            # the old owner had already gone when the second start took the lock: its cleanup window was missed
            record_attempt("after_sigterm", sec, res, reached=False, serves=alive_then,
                           why="the second start won the lock after the old owner had released it: the old "
                               "owner's cleanup window was missed")
        else:
            # a loser, or a WIN WHILE THE OLD OWNER WAS STILL UP (two owners on one store: red, by `serves`)
            record_attempt("after_sigterm", sec, res, reached=True, serves=alive_then)
        if res is not None and res["outcome"] == "won":
            sec.proc.terminate()                     # the winner serves; the harness stops it and goes on
            try:
                sec.proc.wait(timeout=term_wait)
            except subprocess.TimeoutExpired:
                sec.proc.kill()
                sec.proc.wait(timeout=10)
        stopped_reading("after_sigterm")
        if not wait_for(lambda: every_client(fails_since(t_term)), phase_wait):
            pre_fail.append("after the SIGTERM no client saw a failed call (the outage was not observed)")
        variants["sigterm"] = {"owner_exit": term_exit}
        # restart; point `after_lock_taken`: released when the holder file names the restarted owner and its socket
        # does not accept yet (an observed state of the owner's own start-up, no clock)
        b = ScratchOwner(sc, tree, python)
        b.proc = _launch_injected_owner(sc, tree, python, env, work, restart_target, restart_delay, marker, procs)
        owners.append(b)
        labelled["restarted"] = b.proc
        sec = secs["after_lock_taken"]
        sock = sec.socket_path

        def b_past_lock() -> bool:     # the restarted owner's own marker: past its lock step, socket not bound yet
            return select_kill_marker(_read_markers(marker), restart_target, 1)[0] is not None

        wait_for(lambda: b_past_lock() or b.proc.poll() is not None, phase_wait)
        if b.proc.poll() is not None:
            raise HarnessError(f"{cell_id}: the restarted owner exited with {b.proc.returncode} before its start-up "
                               f"marker: {_tail((sc.root / 'owner.log').read_text(errors='replace'), 300)}")
        if not b_past_lock():
            record_attempt("after_lock_taken", sec, None, reached=False,
                           why=f"the restarted owner's start-up marker never appeared within {phase_wait:g}s")
        elif read_holder(db)[0] != b.proc.pid:
            why = (f"the restarted owner (pid {b.proc.pid}) is past its lock step, but the store-maintenance lock's "
                   f"holder file names {read_holder(db)[0]}, not it: it started without having taken the lock")
            record_attempt("after_lock_taken", sec, None, reached=False, why=why, defect=True)
            reds.append(f"S5 attempt after_lock_taken: {why}")
        elif socket_accepts(sock):
            record_attempt("after_lock_taken", sec, None, reached=False,
                           why="the restarted owner's socket already accepted when its marker was observed")
        else:
            sec.go()
            res = resolve_second_owner(sec, attempt_wait, known_pids())
            record_attempt("after_lock_taken", sec, res, reached=True)
        why = _wait_ping(sc, tree, python, env, b.proc)
        if why is not None:
            raise HarnessError(f"{cell_id}: the owner did not (re)start: {why}")
        t_b = time.monotonic()
        reconnected["after_sigterm"] = wait_for(lambda: every_client(acks_since(t_b, 2)), phase_wait)
        # (2) SIGKILL, then the outage
        t_kill = time.monotonic()
        b.proc.kill()
        kill_exit = b.proc.wait(timeout=10)
        stopped_reading("after_sigkill")
        if not wait_for(lambda: every_client(fails_since(t_kill)), phase_wait):
            pre_fail.append("after the SIGKILL no client saw a failed call (the outage was not observed)")
        variants["sigkill"] = {"owner_exit": kill_exit}
        # SIBLING scenario, not S5's own step: an OFFLINE REPAIR holds the lock (a stand-in under a non-owner role).
        # The second owner must exit 6 (EXIT_STORE_MAINTENANCE) and leave the store's files alone: nobody else is up,
        # so all three files are compared.
        holder = _hold_maint_lock(python, tree, env, db, procs)
        dig_before = file_digests(db)
        exit_c = _run_second_owner(python, tree, env, owner_log, procs)
        dig_after = file_digests(db)
        _release_maint_lock(holder)
        reds.extend(second_owner_reds("offline repair holds the lock", exit_code=exit_c,
                                      expected_exit=STRESS_EXIT_STORE_MAINTENANCE, before=dig_before, after=dig_after))
        variants["offline_repair_holds_the_lock"] = {
            "exit": exit_c, "expected_exit": STRESS_EXIT_STORE_MAINTENANCE, "digests_unchanged": dig_before == dig_after,
            "holder": "stand-in offline repair (role stress-repair)",
            "scenario": "a sibling of S5, not its second-owner step: the one case that is EXIT_STORE_MAINTENANCE"}
        # point `after_exit`: the SIGKILLed owner has exited, the harness has not restarted it, the lock is free
        sec = secs["after_exit"]
        sec.go()
        res = resolve_second_owner(sec, attempt_wait, known_pids())
        att = record_attempt("after_exit", sec, res, reached=True)
        if res["outcome"] == "won":
            # the second start took the lock and serves: it IS the restarted owner; the harness's own restart is the
            # process that must be refused (exit 1: its holder is an owner)
            d = ScratchOwner(sc, tree, python)
            d.proc = sec.proc
            owners.append(d)
            refused = _run_second_owner(python, tree, env, owner_log, procs)
            att["harness_restart_exit"] = refused
            if refused not in (1, STRESS_EXIT_STORE_MAINTENANCE):
                reds.append(f"S5 attempt after_exit: the harness's restart, after the second start won the lock, "
                            f"exit {refused if refused is not None else 'never (it kept running)'}, expected exit 1 "
                            "or 6 (refused)")
        else:
            d = start_owner()
            labelled["restarted_after_kill"] = d.proc
        t_d = time.monotonic()
        reconnected["after_sigkill"] = wait_for(lambda: every_client(acks_since(t_d, 2)), phase_wait)
        # stop the clients; every one must end inside the client deadline plus the slack
        for cl in clients:
            cl.send("STOP")
        hung_clients = [f"c{cl.idx}" for cl in clients if not _wait_all([cl], "DONE", deadline_s + slack + 10)]
        # SIBLING scenario: a second owner against a SETTLED live owner (the clients stopped). The live holder's role
        # is `owner`, so the code answers exit 1 (OwnerAlreadyRunning), never 6. R6: the 'before' digests are taken at
        # a quiesced moment, and the -shm (the wal-index a live connection rewrites by itself) is not compared; the
        # main file and the -wal change only by a commit and no client is running.
        dig_before, quiesced = quiesced_digests(db)
        exit_e = _run_second_owner(python, tree, env, owner_log, procs)
        dig_after = file_digests(db)
        shm = db.name + "-shm"
        reds.extend(second_owner_reds("settled live owner", exit_code=exit_e, expected_exit=1, before=dig_before,
                                      after=dig_after, skip_files=(shm,)))
        variants["second_owner_live"] = {
            "exit": exit_e, "expected_exit": 1, "scenario": "a sibling of S5: a second owner against a settled live owner",
            "digests_unchanged": all(dig_before.get(k) == dig_after.get(k) for k in dig_before if k != shm),
            "compared": sorted(k for k in dig_before if k != shm), "quiesced_before": quiesced,
            "shm_changed": dig_before.get(shm) != dig_after.get(shm),
            "why_not_6": "the live holder's role is `owner`: the code maps that to OwnerAlreadyRunning (exit 1); "
                         "exit 6 needs a non-owner holder",
            "why_shm_not_compared": "the -shm is shared memory a live connection rewrites on any read: no witness "
                                    "against a second process while an owner is up"}
        d.stop()
        reading2 = take_reading(db, eb, readonly=True, tracked_nodes=sorted(set(tracked_nodes)))
    finally:
        for cl in clients:
            cl.stop()
        for o in owners:
            try:
                o.stop()
            except Exception:
                pass
        for s in secs.values():     # a pre-warmed second start that was never released, or one that lost
            if s.proc.poll() is None and not any(o.proc is s.proc for o in owners):
                try:
                    s.proc.kill()
                    s.proc.wait(timeout=10)
                except Exception:
                    pass

    rows = all_rows()
    report = call_report(rows, deadline_s=deadline_s, slack_s=slack)
    for h in report["hangs"]:
        reds.append(f"S5 hang: call {h['call_id']} took {h['duration_s']}s on a {deadline_s:g}s client deadline")
    if report["lost"]:
        reds.append(f"S5 lost {len(report['lost'])} call(s): launched with no outcome line (first: {report['lost'][0]})")
    for h in hung_clients:
        reds.append(f"S5 hang: client {h} did not end within the deadline plus slack after STOP")
    for k, label in (("after_sigterm", "the SIGTERM restart"), ("after_sigkill", "the SIGKILL restart")):
        if not reconnected.get(k):
            reds.append(f"S5 the clients did not reconnect after {label}")
    attempts.sort(key=lambda a: S5_POINTS.index(a["point"]))    # the design's order (the run takes them as it goes)
    findings: List[str] = []
    for att in attempts:                    # F2: the role-symmetric oracle, per attempt
        judged = judge_second_owner_attempt(att)
        reds.extend(judged["reds"])
        findings.extend(judged["findings"])
    cases = observed_cases(attempts)
    oracle_for = lambda rs, reading: (  # noqa: E731
        oracle_use_reward(before["util"], reading["util"], s5_oracle_calls(method, rs)) if method == "use_reward"
        else oracle_cursor(before["cursors"], reading["cursors"], s5_oracle_calls(method, rs)))
    readings_out: Dict[str, Any] = {}
    for label, key in (("after_sigterm", "after_sigterm"), ("after_sigkill", "after_sigkill")):
        rec = stop_reading[label]
        out = oracle_for(_rows_until(rows, rec["t"]), rec["reading"])
        reds.extend(f"O1 {label}: {p}" for p in out["o1"])
        reds.extend(f"O5 {label}: {p}" for p in out["o5"])
        red4 = _o4_red(label, rec["reading"])
        if red4:
            reds.append(red4)
        readings_out[key] = {"touches_total": out["touches_total"], "wal_bytes": rec["wal_bytes"],
                             "integrity_check": rec["reading"]["integrity_check"]}
    final = oracle_for(rows, reading2)
    reds.extend(f"O1 after_restart: {p}" for p in final["o1"])
    reds.extend(f"O5 after_restart: {p}" for p in final["o5"])
    red4 = _o4_red("after_restart", reading2)
    if red4:
        reds.append(red4)
    readings_out["after_restart"] = {"touches_total": final["touches_total"]}
    floor = read_floor(rf_path, scenario)
    outcome_rows = [r for r in rows if r.get("class")]
    not_seen = list(pre_fail) + s5_missing_points(attempts)
    verdict, why = s5_decide(pre_fail=pre_fail, attempts=attempts, reds=reds, acked_fraction=report["classed_fraction"],
                             floor=floor)
    lost_by_client = {f"c{c}": sum(1 for cid in report["lost"] if cid.startswith(f"c{c}-")) for c in range(n)}
    return _cell_common(
        cell_id, scenario, method, verdict, why, reds,
        window={"target": None, "kill_at_n": None},
        marker={"required": True, "seen": not not_seen, "row": None, "killed": True,
                "what": "observed preconditions, no marker: every client acked before the SIGTERM, saw a failed call "
                        "in each outage, and acked after each restart; and each of the three second-owner attempt "
                        "points was reached" + (f" (NOT seen: {'; '.join(not_seen)})" if not_seen else "")},
        o3={"unacked_by_class": {k: v for k, v in report["by_class"].items() if k not in ("ok", "replayed")},
            "present_unacked": final.get("present_unacked", 0)},
        o4={"reading1": _o4_view(stop_reading["after_sigkill"]["reading"]), "reading2": _o4_view(reading2)},
        o6={"comparisons": 0, "equal": 0, "mismatches": [], "kind": None},
        readings=readings_out, acks=_count_classes(outcome_rows), lost=lost_by_client,
        liveness={"acked_fraction": round(report["classed_fraction"], 4), "floor": floor, "basis": "classed"},
        planned=report["launched"], suppress_retry=False,
        extra={"s5": {"variants": variants, "attempts": attempts, "cases_observed": cases, "findings": findings,
                      "points": dict(S5_POINT_TEXT), "hangs": report["hangs"], "lost_calls": report["lost"],
                      "reconnected": reconnected, "calls_by_class": report["by_class"],
                      "client_deadline_s": deadline_s, "hang_slack_s": slack,
                      "sigterm_vs_sigkill": "the copy straight after SIGTERM follows the owner's own cleanup; the "
                                            "copy straight after SIGKILL is what the dying process left (compare "
                                            "wal_bytes): O1/O4 are read on both, and the final reading follows a "
                                            "clean stop"}},
        not_acked=not_acked_attempts(rows, [r["call_id"] for r in rows if r.get("kind") == "launch"]))


# --- S6: slow disk ----------------------------------------------------------------------------------------


def _measure_baseline(sc: Scratch, tree: Path, python: str, env: Dict[str, str], work: Path, method: str,
                      plan: Dict[str, Any], rf: Dict[str, Any], procs: List[Any]) -> float:
    """The write latency WITHOUT any injected delay: three calls from one client process against a plain owner, on
    nodes (or a person) outside every other set, then a clean stop. -> the median latency in seconds. S6's `latency
    above the baseline` is judged against this, never against the delayed owner's own first call."""
    calls: List[Dict[str, Any]] = []
    rng = random.Random(int(rf["seed"]) * 104729 + 3)
    if method == "use_reward":
        if len(plan.get("spare_nodes", [])) < 3:
            raise HarnessError("S6: the store holds too few spare nodes for the baseline calls")
        for i, node in enumerate(plan["spare_nodes"][:3]):
            rid = str(uuid.UUID(int=rng.getrandbits(128), version=4))
            calls.append({"call_id": f"base-j{i}", "method": method, "request_id": rid, "node_ids": [node],
                          "params": {"node_ids": [node], "action": "mention", "request_id": rid}})
    else:
        if not plan.get("spare_people"):
            raise HarnessError("S6: the store holds no spare person node for the baseline calls (it needs one more "
                               "than the run's N)")
        pid, c0 = plan["spare_people"][0]
        for i in range(3):
            calls.append({"call_id": f"base-j{i}", "method": method, "request_id": None, "person_id": pid,
                          "from_cursor": c0 + i, "params": {"person_id": pid, "from_cursor": c0 + i}})
    owner = ScratchOwner(sc, tree, python)
    procs.append(owner)
    if not owner.start():
        raise HarnessError(f"S6 baseline: the plain owner did not start: {owner.reason}")
    cl = None
    try:
        cl, ack = _spawn_client(python, env, work, procs, 99, name="base", tree=tree, home=sc.home, calls=calls)
        if not _wait_all([cl], "READY", 60):
            raise HarnessError("S6 baseline: the client never became ready")
        cl.send("GO")
        if not _wait_all([cl], "PHASE1_DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError("S6 baseline: the client neither finished nor exited")
        cl.send("STOP")
        _wait_all([cl], "DONE", STRESS_PHASE_WAIT_S)
    finally:
        if cl is not None:
            cl.stop()
        owner.stop()
    rows = _outcome_rows(ack)
    lat = sorted(r["t_reply"] - r["t_send"] for r in rows if _acked_class(r))
    if len(lat) < 3:
        raise HarnessError(f"S6 baseline: only {len(lat)} of 3 baseline calls were acked on a plain owner")
    return lat[len(lat) // 2]


def _file_stamp(path: Path) -> Optional[Tuple[int, int]]:
    """(inode, mtime_ns), or None when the file is absent."""
    st = _stat_or_absent(path)
    return None if st is None else (st.st_ino, st.st_mtime_ns)


def publish_record(before: Optional[Tuple[int, int]], at_go: Optional[Tuple[int, int]],
                   at_phase1_done: Optional[Tuple[int, int]], go_wall_ns: int, warnings: List[str]) -> Dict[str, Any]:
    """What an S6 cell saw of its injected owner's start publish, from `<home>/snapshots/own.db` (replaced at the
    end of a build). `before` is its stamp before that owner was spawned: in a cell that measured the baseline, the
    plain owner of the baseline has already left one, so `present` alone says nothing and `written_by_this_owner`
    (a stamp other than `before`) is the signal."""
    last = at_phase1_done
    return {
        "own_db_left_by_earlier_owner": before is not None,
        "own_db_at_go": at_go is not None, "own_db_at_phase1_done": at_phase1_done is not None,
        "own_db_written_by_this_owner_at_go": at_go is not None and at_go != before,
        "own_db_written_by_this_owner_at_phase1_done": at_phase1_done is not None and at_phase1_done != before,
        "own_db_mtime_minus_go_s": None if last is None else round((last[1] - go_wall_ns) / 1e9, 4),
        "note": "own.db present means a publish build is over, not that the owner's lock has just been released "
                "(the file is written after the lock is free). The mtime, taken at the end of the first round, is "
                "compared with GO on the wall clock",
        "warnings": list(warnings),
    }


def run_cell_s6(sc: Scratch, tree: Path, python: str, eb, rf: Dict[str, Any], rf_path: Path, scenario: str,
                method: str, plan: Dict[str, Any], *, suppress_retry: bool = False,
                inject_override: Optional[str] = None, procs: Optional[List[Any]] = None,
                baselines: Optional[Dict[str, float]] = None, **_unused) -> Dict[str, Any]:
    """S6 (`S6-under`, `S6-over`). A delay is injected into the op's `_*_execute` (it returns after COMMIT, inside the
    owner's write lock), at the level the run file holds for this scenario: UNDER the 2.0 s client deadline (every
    call acked, latency up, no errors) or OVER it (timeouts, classed under O3; a same-id retry replays; no
    duplicate). One call per client (N=4): the over level makes the lock-holder's reply late and the others wait on
    the lock until the owner's 1.0 s budget refuses them. The delay APPLIED only if the marker shows the function
    ran AND the slowest call is above the baseline by the stated margin (C2-e): else BLIND. The retries of the over
    level go one client at a time, timed-out clients first, because every retry needs the same lock the delay holds.
    NAMED GAP (reported): the delay slows the Python call, not the device, so fsync is not covered; and there is no
    Python-level WAL-checkpoint call in the owner to put the second delay on (S6_NOT_COVERED)."""
    procs = procs if procs is not None else []
    baselines = baselines if baselines is not None else {}
    level = scenario.split("-", 1)[1]
    delay = s6_levels(rf)[level]
    target, kill_n = STRESS_WINDOWS[(scenario, method)]
    if inject_override:
        target = inject_override
    margin = float(rf.get("s6_margin_frac", STRESS_S6_MARGIN_FRAC))
    deadline_s = float(rf.get("client_deadline_s", STRESS_CLIENT_DEADLINE_S))
    cell_id, db, work, calls_by_client, flat = _cell_prelude(sc, scenario, method, plan, k=1)
    env = _child_env(sc, tree, python, with_instrument=False)
    if method not in baselines:
        baselines[method] = _measure_baseline(sc, tree, python, env, work, method, plan, rf, procs)
    baseline = baselines[method]
    tracked_nodes = sorted({nid for c in flat for nid in c.get("node_ids", [])})
    before = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes, full=False)
    marker = work / "windows.jsonl"
    own_db = sc.home / "snapshots" / "own.db"
    own_before = _file_stamp(own_db)
    owner_log = sc.root / "owner.log"
    log_from = owner_log.stat().st_size if owner_log.exists() else 0
    owner = _start_injected_owner(sc, tree, python, env, work, target, delay, marker, procs, cell_id)
    clients: List[_StressClient] = []
    ack_paths: Dict[str, Path] = {}
    try:
        for c, calls in enumerate(calls_by_client):
            cl, ack_paths[f"c{c}"] = _spawn_client(python, env, work, procs, c, name=f"c{c}", tree=tree,
                                                   home=sc.home, calls=calls)
            clients.append(cl)
        if not _wait_all(clients, "READY", 60):
            raise HarnessError(f"{cell_id}: a client process never became ready")
        own_at_go, go_wall_ns = _file_stamp(own_db), time.time_ns()
        for cl in clients:
            cl.send("GO")
        if not _wait_all(clients, "PHASE1_DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a client neither finished its calls nor exited")
        # read BEFORE any RETRY is sent: a retry's marker must not pass for the first round's
        first_markers = [r for r in _read_markers(marker) if r.get("target") == target]
        own_at_done = _file_stamp(own_db)
        first = {name: _outcome_rows(p) for name, p in ack_paths.items()}
        if suppress_retry:
            order: List[_StressClient] = []
            for cl in clients:
                cl.send("STOP")
        else:
            # timed-out clients first: their retry is a replay of a write that committed, and it needs the lock
            order = sorted(clients, key=lambda cl: 0 if any(r["class"] == "timeout" for r in first[f"c{cl.idx}"]) else 1)
        for cl in order:
            cl.send("RETRY")
            if not _wait_all([cl], "DONE", STRESS_PHASE_WAIT_S):
                raise HarnessError(f"{cell_id}: a client neither finished its retry nor exited")
        if suppress_retry and not _wait_all(clients, "DONE", STRESS_PHASE_WAIT_S):
            raise HarnessError(f"{cell_id}: a client did not exit")
        marker_rows = [r for r in _read_markers(marker) if r.get("target") == target]
        owner_alive = owner.poll() is None
        _stop_proc(owner)
        reading2 = take_reading(db, eb, readonly=True, tracked_nodes=tracked_nodes)
    finally:
        for cl in clients:
            cl.stop()
        if owner.poll() is None:
            owner.kill()
            owner.wait(timeout=10)

    rows_by_client = {name: _outcome_rows(p) for name, p in ack_paths.items()}
    lines = [r for rs in rows_by_client.values() for r in rs]
    by_call: Dict[str, List[Dict[str, Any]]] = {}
    for r in lines:
        by_call.setdefault(r["call_id"], []).append(r)
    first_rows = [r for r in lines if r["attempt"] == 1]

    def acked(cid: str) -> bool:
        return any(_acked_class(r) for r in by_call.get(cid, []))

    lat = [r["t_reply"] - r["t_send"] for r in first_rows]
    delay_ok, delay_why = delay_applied(markers=first_markers, all_markers=marker_rows, latencies=lat,
                                        baseline_s=baseline, delay_s=delay, margin_frac=margin, deadline_s=deadline_s)
    first_classes = _count_classes(first_rows)
    if delay_ok and level == "over" and not first_classes.get("timeout"):
        delay_ok, delay_why = False, "no first-attempt call timed out: the over level never exceeded the client deadline"
    planned = {f"c{c}": len(cs) for c, cs in enumerate(calls_by_client)}
    lost = lost_report(planned, ack_paths)
    acked_fraction = sum(1 for c in flat if acked(c["call_id"])) / max(1, len(flat))
    classed_fraction = 1.0 - (sum(lost.values()) / max(1, len(flat)))
    floor = read_floor(rf_path, scenario)
    reds: List[str] = []
    out = _tally(method, flat, before, reading2, acked, by_call)
    reds.extend("O1 after_restart: " + p for p in out["o1"])
    reds.extend("O5 after_restart: " + p for p in out["o5"])
    red4 = _o4_red("final", reading2)
    if red4:
        reds.append(red4)
    if not owner_alive:
        reds.append(f"{scenario}: the owner died during the cell")
    if level == "under":
        errs = {k: v for k, v in first_classes.items() if k != "ok"}
        if errs:
            reds.append(f"S6-under: first-attempt call(s) were not ok ({errs}): the under level must show no errors")
    o6: Dict[str, Any] = {"comparisons": 0, "equal": 0, "mismatches": [],
                          "kind": "bytes" if method == "use_reward" else "cursor"}
    if level == "over":
        for c in flat:
            rows = by_call.get(c["call_id"], [])
            if not any(r["attempt"] == 1 and r["class"] == "timeout" for r in rows):
                continue
            rr = [r for r in rows if r["attempt"] >= 2 and _acked_class(r)]
            if not rr:
                continue
            if method == "use_reward":
                nid = c["node_ids"][0]
                if _touch_count(before["util"].get(nid), reading2["util"].get(nid)) != 1:
                    continue
                original = _orig_use_reward_ack(nid, reading2["rows"][nid])
                cmp_ = o6_compare(method, original, {"status": "ok", "result": rr[0]["fields"]["result"]})
            else:
                if reading2["cursors"].get(c["person_id"], 0) < c["from_cursor"] + 1:
                    continue
                original = {"applied": True, "cursor": c["from_cursor"] + 1, "reason": None}
                cmp_ = o6_compare(method, original, rr[0]["fields"]["result"])
            if rr[0]["class"] != "replayed":
                reds.append(f"S6-over the same-id retry of {c['call_id']} was answered {rr[0]['class']}, expected "
                            "replayed")
            o6["comparisons"] += 1
            if cmp_["equal"]:
                o6["equal"] += 1
            else:
                o6["mismatches"].append({"call_id": c["call_id"], "kind": cmp_["kind"], "detail": cmp_["detail"]})
        if o6["mismatches"]:
            reds.append(f"O6 {len(o6['mismatches'])} replayed ack(s) differ from the original "
                        f"({o6['mismatches'][0]['call_id']})")
    basis = "classed" if level == "over" else "acked"
    verdict, why = decide_verdict(
        marker_seen=delay_ok, kill_scenario=True, forced_replay=(level == "over"), o6_comparisons=o6["comparisons"],
        acked_fraction=classed_fraction if basis == "classed" else acked_fraction, floor=floor, control=False,
        reds=reds, window_label="injected delay (marker and latency above baseline): " + delay_why)
    # the injected owner does not run `main()`, so its log holds only WARNING and above, without a level name: a
    # successful publish (INFO) is never in it, and every publish line that is there is a warning or an error
    log_text = owner_log.read_bytes()[log_from:].decode(errors="replace") if owner_log.exists() else ""
    publish = publish_record(own_before, own_at_go, own_at_done, go_wall_ns,
                             [ln for ln in log_text.splitlines() if "snapshot publish" in ln])
    if verdict == "BLIND" and not publish["own_db_written_by_this_owner_at_go"]:
        why += "; the owner's start publish had not written own.db by GO"
    return _cell_common(
        cell_id, scenario, method, verdict, why, reds,
        window={"target": target, "kill_at_n": kill_n},
        marker={"required": True, "seen": delay_ok, "row": first_markers[0] if first_markers else None,
                "killed": False,
                "what": "the owner's window marker at the end of the first round (the injected function ran) AND the "
                        "slowest first call above the baseline by the margin"},
        o3={"unacked_by_class": _unacked_by_class(flat, by_call), "present_unacked": out.get("present_unacked", 0)},
        o4={"reading1": None, "reading2": _o4_view(reading2)}, o6=o6,
        readings={"after_restart": {"touches_total": out["touches_total"]}},
        acks=_count_classes(lines), lost=lost,
        liveness={"acked_fraction": round(classed_fraction if basis == "classed" else acked_fraction, 4),
                  "floor": floor, "basis": basis}, planned=len(flat), suppress_retry=suppress_retry,
        extra={"s6": {"level": level, "delay_s": delay, "client_deadline_s": deadline_s, "baseline_s": round(baseline, 4),
                      "max_latency_s": round(max(lat) if lat else 0.0, 4), "margin_frac": margin,
                      "delay_applied": delay_ok, "why_not_applied": delay_why, "target": target,
                      "first_attempt_classes": first_classes, "fsync_gap": S6_NOT_COVERED["fsync"],
                      "first_round_markers": len(first_markers), "all_markers": len(marker_rows),
                      "first_attempt_not_acked": not_acked_attempts(first_rows), "owner_publish": publish,
                      "not_covered": dict(S6_NOT_COVERED)}},
        not_acked=not_acked_attempts(lines, [c["call_id"] for c in flat]))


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
    lines = [f"Stress test slice {rep.get('slice', 1)} (part of #2652, job B)",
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
        s5 = c.get("s5") or {}
        if s5.get("attempts"):
            lines.append("           second-owner attempts inside the restart gap (S5):")
            lines += ["             " + ln for ln in format_attempt_table(s5["attempts"])]
            for f in s5.get("findings", []):
                lines.append(f"             finding: {f}")
    for na_ in rep.get("not_applicable", []):
        lines.append(f"not applicable: {na_['id']} -- {na_['reason']} (stated here; never a cell, never a pass)")
    # `not_in_slice_1` is the pre-fold key of the same list: an old-shaped report still prints
    not_covered = rep.get("not_covered", rep.get("not_in_slice_1", []))
    lines += ["", f"not covered in slice {rep.get('slice', 1)}: " + "; ".join(list(not_covered)
                                                       + ["uncovered owner write methods (no effect rule): "
                                                          + (", ".join(rep.get("uncovered_write_methods", []))
                                                             or "none")])
              + "; the vector part of O4 reads not_applicable when the store has no vec_nodes"]
    camp = rep["campaign"]
    lines += [f"campaign: {camp['verdict']} (control fired: {camp['control_fired']}) -> exit {camp['exit']}"]
    if rep.get("wall_seconds") is not None:
        lines.append(f"wall time of the campaign: {rep['wall_seconds']} s")
    if camp.get("reason"):
        lines.append("           " + camp["reason"])
    return "\n".join(lines)


def _run_stress(args, live_home: Path, tree: Path, python: str, base: Path) -> int:
    ops = [o.strip() for o in (args.stress_ops or ",".join(STRESS_DEFAULT_OPS)).split(",") if o.strip()]
    groups = [s.strip() for s in (args.stress_scenarios or ",".join(STRESS_SCENARIOS)).split(",") if s.strip()]
    procs: List[Any] = []
    sc: Optional[Scratch] = None
    t_start = time.monotonic()
    try:
        scenarios = expand_scenarios(groups)       # S6 -> its two levels; S0/S7/S8 refused, naming them (not stubbed)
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
                       marker_wait_s=float(args.stress_marker_wait or STRESS_MARKER_WAIT_S),
                       extra={"slice": 2, "floor_basis": {s: STRESS_FLOOR_BASIS[s] for s in scenarios},
                              "s3_delay_s": STRESS_S3_DELAY_S, "s6_levels": dict(STRESS_S6_LEVELS), "s6_margin_frac": STRESS_S6_MARGIN_FRAC,
                              "s6_calls_per_client": 1, "client_deadline_s": STRESS_CLIENT_DEADLINE_S,
                              "hang_slack_s": STRESS_HANG_SLACK_S, "s5_calls": STRESS_S5_CALLS,
                              "s5_nodes_per_client": STRESS_S5_NODES_PER_CLIENT,
                              "s5_pace_s": STRESS_S5_PACE_S, "s5_backoff_s": STRESS_S5_BACKOFF_S,
                              "s5_phase_wait_s": STRESS_S5_PHASE_WAIT_S, "s5_term_wait_s": STRESS_S5_TERM_WAIT_S,
                              "s5_attempt_wait_s": STRESS_S5_ATTEMPT_WAIT_S, "s5_points": dict(S5_POINT_TEXT),
                              "s5_cleanup_target": S5_CLEANUP_TARGET, "s5_cleanup_delay_s": STRESS_S5_CLEANUP_DELAY_S,
                              "s5_restart_target": S5_RESTART_TARGET, "s5_restart_delay_s": STRESS_S5_RESTART_DELAY_S,
                              "windows": {f"{sc_}/{m_}": STRESS_WINDOWS[(sc_, m_)][0] for sc_ in scenarios
                                          for m_ in ops if (sc_, m_) in STRESS_WINDOWS},
                              "window_needed": {s: ("observed preconditions and the three second-owner attempt "
                                                    "points (no marker)" if s == "S5" else
                                                    "the owner's window marker") for s in scenarios}})
        rf = json.loads(rf_path.read_text())
        plan = pick_workload(sc.snapshot, ops, rf["n"], rf["calls_per_client"], rf["seed"])

        cells = []
        baselines: Dict[str, float] = {}
        na = not_applicable_cells(groups, ops)
        skip = {c["id"] for c in na}
        runners = {"S3": run_cell_s3, "S4": run_cell_s4, "S5": run_cell_s5}
        for scenario in scenarios:
            for method in ops:
                if f"{scenario}/{method}" in skip:
                    continue
                kw = dict(suppress_retry=bool(args.stress_suppress_retry),
                          inject_override=overrides.get(f"{scenario}/{method}"), procs=procs)
                if scenario in ("S1", "S2", "S2-unverdicted"):
                    cells.append(run_cell(sc, tree, python, eb, rf, rf_path, scenario, method, plan, **kw))
                    if scenario == "S2" and ("S2-m1", method) in STRESS_CONTROLS:
                        m1_tree = build_m1_tree(tree, sc.root / "m1-tree")
                        kw["inject_override"] = overrides.get(f"S2-m1/{method}")
                        cells.append(run_cell(sc, m1_tree, python, eb, rf, rf_path, scenario, method, plan,
                                              label="S2-m1", **kw))
                elif scenario.startswith("S6"):
                    cells.append(run_cell_s6(sc, tree, python, eb, rf, rf_path, scenario, method, plan,
                                             baselines=baselines, **kw))
                else:
                    cells.append(runners[scenario](sc, tree, python, eb, rf, rf_path, method, plan, **kw))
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
        "mode": "stress", "slice": 2, "seat": socket.gethostname(), "python": sys.version.split()[0],
        "builds": {"harness": sqlite3.sqlite_version, "client": sqlite_v, "owner": sqlite_v},
        "deployed_tag": _deployed_tag(live_home), "tree": str(tree), "run_file": rf, "run_file_path": str(rf_path),
        "pre_run_o4": {"note": pre_note, "fts_id_sets": pre["fts_id_sets"], "vector_mirror": pre["vector_mirror"]},
        "cells": cells,
        "campaign": {"verdict": verdict, "reason": reason, "exit": code,
                     "control_fired": any(c["control"] and c["verdict"] == "red" for c in cells)},
        "uncovered_write_methods": uncovered_write_methods(write_methods),
        "not_covered": stress_not_covered(),
        "not_applicable": na, "wall_seconds": round(time.monotonic() - t_start, 1),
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
