#!/usr/bin/env python3
"""backup_remote_repair -- read, and explicitly repair, a diverged off-disk backup remote
(engram-alpha#4205).

    python3 tools/backup_remote_repair.py --status [--home PATH]
    python3 tools/backup_remote_repair.py --repair [--home PATH] [--max-blob-bytes N]
    python3 tools/backup_remote_repair.py --squash-unpushed [--home PATH] [--max-blob-bytes N] [--dry-run]

``--home`` overrides ``ENGRAM_HOME`` (default ``~/.engram``).  Stdlib only; refuses by default.

``--status`` prints ``backup-push-status.json`` (or ``absent``) and the live ahead/behind of the
current branch against its upstream (local refs only, no network).

``--repair`` force-pushes (``--force-with-lease``) ONLY when every check passes, in this order:

  1. control: every file under ``$ENGRAM_HOME/secrets/`` (when that directory exists) must match
     at least one secret pattern, else the scan proves nothing -> exit 5
     ``control failed: pattern matched M of N key files``.  With no key file at all it prints
     ``control: no key files under secrets/; pattern unproven on this seat`` and continues.
  2. tracked-tree secret scan (``git grep -I -l -E``) -> any hit: exit 2, paths printed
     (contents never printed).
  3. no tracked blob larger than ``--max-blob-bytes`` (default 100 MB) anywhere in history
     -> exit 4, paths printed.  This tool never rewrites history.
  4. fetch, then every remote-only commit must be a same-message "twin" of a local-only commit
     (the amend signature) -> otherwise exit 3, the non-twin commits printed.
  4b. the ADDED lines of the not-yet-pushed commits (``git log -p -m upstream..branch``, merge
     commits included) get the same secret scan, so a key committed then deleted, or added
     only in a merge resolution, still refuses (exit 2).  The diff is read as plain text: binary
     files via ``--text``, colour, textconv and external diff off, and file headers skipped by
     state, so a key on a line that itself starts with ``++`` is still seen.
  5. ``git push --force-with-lease=<branch>:<upstream> <remote> <branch>`` (a plain ``git push``
     when nothing is behind), re-fetch, print ahead/behind and update the status file.

``--squash-unpushed`` (#5017) squashes the commits not yet pushed into ONE commit of the current tree, for a
seat whose unpushed history carries an oversize blob the host refuses.  Local refs only: no fetch, no push, no
network.  Refuses (non-zero exit, one line on stderr, nothing changed) in this order:

  1. HEAD is not on a branch whose upstream is a remote-tracking ref -> exit 1.
  2. another process holds ``db-backup/.pending/drainer.lock`` (an active snapshot drain) -> exit 7.
  3. the upstream is not an ancestor of the branch (the same condition as behind > 0) -> exit 3 (use --repair first);
     ahead 0 -> "nothing to squash", exit 0.
  4. no blob larger than ``--max-blob-bytes`` in the unpushed commits -> exit 6.  The gate is the fact, never
     ``backup-push-status.json`` (a push that runs out of time records ``timeout``, never the host's reason);
     the file's ``result`` is printed as context only.
  5. a blob larger than ``--max-blob-bytes`` in HEAD's own tree -> exit 4, paths printed: squashing cannot help.
  6. ``--dry-run`` prints the plan and stops.

Then, with OLD = the branch tip read once: (7) the local-only ref ``refs/engram/pre-squash/<UTC stamp>`` is
written at OLD; (8) ``git commit-tree OLD^{tree} -p <upstream>`` makes the squash commit; (9) the branch moves
with a compare-and-swap, ``git update-ref refs/heads/<branch> NEW OLD``: a commit that landed meanwhile (the
sync snapshot path takes no lock) makes the swap refuse -> the kept ref is deleted, exit 8, nothing lost.  The
index and the working tree are never read or written.  (10) the result is verified (tree equal to OLD's,
parent == upstream, no oversize blob left); (11) the new HEAD, the kept ref and the size of the pack the next
push sends are printed.  A hand push is then needed (the worker's push has a time limit, 300 s, and a first push can need longer).

Transition shape (#5039): when the upstream still tracks the single ``knowledge.sql`` and the branch tip holds the
split layout, the squash keeps the two-commit shape.  A layout-only commit L, cut from the upstream's own committed
dump (parent: the upstream), comes first; the squash commit sits on L, and the one compare-and-swap moves the branch
onto it.  Verification also checks L (parts join to the upstream's file, diff is layout-only).  ``--dry-run`` names
both commits.  A layout commit that cannot be made refuses (exit 1) with nothing changed.  An upstream that is
already split: unchanged, one commit.

The kept ref holds the oversize blobs locally; ``--repair``'s history scan skips ``refs/engram/*`` for that reason.

Never automatic: nothing calls this but a human or an agent that was told to.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from datetime import datetime, timezone
from pathlib import Path

try:
    import fcntl
except ImportError:  # pragma: no cover - non-POSIX
    fcntl = None

_PKG_ROOT = str(Path(__file__).resolve().parent.parent)
if _PKG_ROOT not in sys.path:
    sys.path.append(_PKG_ROOT)
from tools import _owner_read as owner_read  # noqa: E402

STATUS_NAME = "backup-push-status.json"
DEFAULT_MAX_BLOB_BYTES = 100 * 1000 * 1000

# POSIX-ERE-compatible, so the same text serves `git grep -E` and Python's re.
SECRET_PATTERNS = (
    r"sk-ant-[a-z0-9]+-[A-Za-z0-9_-]{20,}",
    r"ghp_[A-Za-z0-9]{20,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AKIA[0-9A-Z]{16}",
    r"-----BEGIN (RSA|OPENSSH|EC|PGP) PRIVATE KEY",
)

EXIT_ERROR, EXIT_SECRET, EXIT_NON_TWIN, EXIT_OVERSIZE, EXIT_CONTROL = 1, 2, 3, 4, 5
EXIT_NOT_SIZE, EXIT_BUSY, EXIT_RACED = 6, 7, 8
KEPT_REF_PREFIX = "refs/engram/pre-squash/"
DRAINER_LOCK_REL = Path("db-backup") / ".pending" / "drainer.lock"  # the snapshot worker's _drainer_lock file


def _git(home, *args, input_=None):
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    return subprocess.run(["git", *args], cwd=home, capture_output=True, text=True, env=env, input=input_)


def _branch(home):
    r = _git(home, "symbolic-ref", "--short", "-q", "HEAD")
    return r.stdout.strip() if r.returncode == 0 else None


def _upstream(home, branch):
    r = _git(home, "rev-parse", "--abbrev-ref", "--symbolic-full-name", "@{u}")
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip()
    return f"origin/{branch}"


def _ahead_behind(home, branch, upstream):
    r = _git(home, "rev-list", "--left-right", "--count", f"{branch}...{upstream}")
    if r.returncode != 0:
        return None
    a, b = r.stdout.split()
    return int(a), int(b)


def _fmt_ab(ab):
    return "no upstream" if ab is None else f"ahead {ab[0]} behind {ab[1]}"


def _control(home):
    """-> (matched, total) over $home/secrets/*; (0, 0) when there is no such directory."""
    d = Path(home) / "secrets"
    if not d.is_dir():
        return (0, 0)
    files = [p for p in sorted(d.rglob("*")) if p.is_file()]
    regs = [re.compile(p) for p in SECRET_PATTERNS]
    matched = 0
    for p in files:
        try:
            text = p.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if any(rg.search(text) for rg in regs):
            matched += 1
    return (matched, len(files))


def _secret_hits(home):
    args = ["grep", "-I", "-l", "-E"]
    for p in SECRET_PATTERNS:
        args += ["-e", p]
    r = _git(home, *args)
    if r.returncode == 1:
        return []
    if r.returncode != 0:
        raise RuntimeError(f"git grep failed: {r.stderr.strip()}")
    return [ln for ln in r.stdout.splitlines() if ln]


def _added_line_hits(home, rng):
    """Commits in `rng` whose ADDED lines match a secret pattern, so a key committed and
    then deleted inside the not-yet-pushed range is still caught. -> [short sha].
    `-m` makes `git log -p` print a merge commit's diff against each parent (without it a
    merge prints none, so a key added only in a conflict resolution is invisible); never
    `--first-parent`, which would skip commits that arrived through the merged-in side.
    The merge diff format is pinned with `-c log.diffMerges=separate` because `-m` honours that
    config key (`off`/`none` print no diff for a merge, `dense-combined`/`cc` print a `@@@` form
    the parser does not read); the key exists from git 2.31, an older git ignores the unknown
    `-c` key and `-m` alone already prints separate diffs there.  (The `--diff-merges=separate`
    flag is not used: an older git would reject it.)
    The diff is read as plain text whatever the repo or user config says: `--text` so a file git
    treats as binary still prints its lines, `--no-color` so a forced `color.ui`/`color.diff`
    does not prefix every line with ANSI codes, `--no-textconv` and `--no-ext-diff` so a
    converter or external driver cannot change or hide the lines.
    The output is parsed by state, not by a `+` prefix filter: a `diff --git`/`diff --cc` line
    opens a file header, the header lasts until the next `@@ ` hunk line, and inside a hunk
    every `+` line is an added line whatever follows the `+` (a content line `++x` prints as
    `+++x`).  `@@commit <sha>` is checked first and resets the state."""
    # `--text` pushes raw file bytes through, so read BYTES (a text-mode pipe would translate a
    # lone "\r" into "\n" and strip the "+" off the line after it), decode lossily (a binary file
    # that is not valid UTF-8 must not raise), and split on "\n" only: `str.splitlines()` also breaks at \x0c, \x0b,
    # \x1c-\x1e, \x85 and U+2028/9, which lets a content line fake a `diff --git ` header line.
    env = {**os.environ, "GIT_TERMINAL_PROMPT": "0"}
    r = subprocess.run(
        ["git", "-c", "log.diffMerges=separate", "log", "-p", "-m", "--no-color", "--no-ext-diff", "--no-textconv", "--text",
         "-U0", "--format=@@commit %H", rng],
        cwd=home, capture_output=True, env=env,
    )
    if r.returncode != 0:
        err = r.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"git log -p {rng} failed: {err}")
    regs = [re.compile(p) for p in SECRET_PATTERNS]
    hits, cur, in_header = [], None, False
    for ln in r.stdout.decode("utf-8", errors="replace").split("\n"):
        if ln.startswith("@@commit "):
            cur, in_header = ln[9:17], False
        elif ln.startswith(("diff --git ", "diff --cc ")):
            in_header = True
        elif in_header:
            if ln.startswith("@@ "):
                in_header = False
        elif ln.startswith("+") and cur and cur not in hits:
            if any(rg.search(ln) for rg in regs):
                hits.append(cur)
    return hits


def _big_blobs(home, limit, rev_args):
    """-> {blob sha: (size, path)} for every blob over `limit` in `git rev-list --objects <rev_args>`
    (sizes from `git cat-file --batch-check`, local only)."""
    revs = _git(home, "rev-list", "--objects", *rev_args)
    if revs.returncode != 0:
        raise RuntimeError(f"git rev-list failed: {revs.stderr.strip()}")
    r = subprocess.run(
        ["git", "cat-file", "--batch-check=%(objecttype) %(objectname) %(objectsize) %(rest)"],
        cwd=home, input=revs.stdout, capture_output=True, text=True,
    )
    if r.returncode != 0:
        raise RuntimeError(f"git cat-file failed: {r.stderr.strip()}")
    big = {}
    for ln in r.stdout.splitlines():
        parts = ln.split(" ", 3)
        if len(parts) >= 3 and parts[0] == "blob" and parts[2].isdigit() and int(parts[2]) > limit:
            big[parts[1]] = (int(parts[2]), parts[3] if len(parts) > 3 else "")
    return big


def _oversize_blobs(home, limit):
    # `--exclude` must come before `--all`.  refs/engram/* is the local-only namespace (the kept ref of
    # --squash-unpushed): it is never pushed, so what it holds is not history that will be pushed.
    return _big_blobs(home, limit, ["--exclude=refs/engram/*", "--all"])


def _messages(home, rng):
    """-> list of (sha, full message) for the commits in `rng`."""
    r = _git(home, "log", "--format=%H%x00%B%x01", rng)
    if r.returncode != 0:
        raise RuntimeError(f"git log {rng} failed: {r.stderr.strip()}")
    out = []
    for chunk in r.stdout.split("\x01"):
        chunk = chunk.strip("\n")
        if "\x00" in chunk:
            sha, msg = chunk.split("\x00", 1)
            out.append((sha.strip(), msg.strip()))
    return out


def _write_status(home, result, stderr, sha, ab):
    path = Path(home) / STATUS_NAME
    prev = {}
    try:
        loaded = json.loads(path.read_text(encoding="utf-8"))
        prev = loaded if isinstance(loaded, dict) else {}
    except (OSError, ValueError):
        pass
    now = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    doc = {
        "last_attempt_utc": now,
        "last_success_utc": now if result == "ok" else prev.get("last_success_utc"),
        "last_commit_sha": sha,
        "result": result,
        "stderr_tail": "" if result == "ok" else stderr.strip()[-300:],
        "ahead": ab[0] if ab else None,
        "behind": ab[1] if ab else None,
        "rewrite_guard": prev.get("rewrite_guard", "installed"),
    }
    tmp = path.with_name("." + path.name + ".tmp")
    # #4380: deterministic tmp name, so a link planted there must not be written through:
    # unlink it (removes the link, never its target), then create fresh with O_EXCL|O_NOFOLLOW.
    try:
        os.unlink(str(tmp))
    except FileNotFoundError:
        pass
    fd = os.open(str(tmp), os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(json.dumps(doc, indent=2) + "\n")
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)


def cmd_status(home) -> int:
    p = Path(home) / STATUS_NAME
    print(f"{STATUS_NAME}: " + (p.read_text(encoding="utf-8").rstrip() if p.exists() else "absent"))
    branch = _branch(home)
    if branch is None:
        print("git: detached HEAD or not a repository")
        return 0
    sb = _git(home, "status", "-sb")
    if sb.returncode == 0 and sb.stdout:
        print("git status -sb: " + sb.stdout.splitlines()[0])
    print("git: " + _fmt_ab(_ahead_behind(home, branch, _upstream(home, branch))))
    return 0


def cmd_repair(home, max_blob_bytes) -> int:
    branch = _branch(home)
    if branch is None:
        print("refusing: HEAD is not on a branch", file=sys.stderr)
        return EXIT_ERROR

    matched, total = _control(home)
    if total == 0:
        # Neither a pass nor a fail: with no key file to match, the patterns are unproven here.
        print("control: no key files under secrets/; pattern unproven on this seat")
    elif matched != total:
        print(f"control failed: pattern matched {matched} of {total} key files")
        return EXIT_CONTROL
    try:
        hits = _secret_hits(home)
        if hits:
            print("refusing: secret-shaped content in tracked files (contents not shown):")
            for h in hits:
                print(f"  {h}")
            return EXIT_SECRET
        big = _oversize_blobs(home, max_blob_bytes)
    except RuntimeError as e:
        print(f"refusing: {e}", file=sys.stderr)
        return EXIT_ERROR
    if big:
        print(f"refusing: tracked blob(s) over {max_blob_bytes} bytes (history is never rewritten here):")
        for sha, (size, path) in sorted(big.items(), key=lambda kv: kv[1][1]):
            print(f"  {path or sha} ({size} bytes)")
        return EXIT_OVERSIZE

    upstream = _upstream(home, branch)
    remote = upstream.split("/", 1)[0]
    f = _git(home, "fetch", remote)
    if f.returncode != 0:
        print(f"refusing: fetch failed: {f.stderr.strip()}", file=sys.stderr)
        return EXIT_ERROR
    try:
        remote_only = _messages(home, f"{branch}..{upstream}")
        local_msgs = {m for _, m in _messages(home, f"{upstream}..{branch}")}
    except RuntimeError as e:
        print(f"refusing: {e}", file=sys.stderr)
        return EXIT_ERROR
    non_twins = [(s, m) for s, m in remote_only if m not in local_msgs]
    if non_twins:
        print("refusing: remote-only commits that are not twins of a local commit:")
        for s, m in non_twins:
            print(f"  {s[:8]} {m.splitlines()[0] if m else ''}")
        return EXIT_NON_TWIN

    try:
        added = _added_line_hits(home, f"{upstream}..{branch}")
    except RuntimeError as e:
        print(f"refusing: {e}", file=sys.stderr)
        return EXIT_ERROR
    if added:
        print("refusing: secret-shaped content in lines added by not-yet-pushed commits "
              "(contents not shown; deleting the file later does not help):")
        for c in added:
            print(f"  commit {c}")
        return EXIT_SECRET

    ab = _ahead_behind(home, branch, upstream)
    sha = _git(home, "rev-parse", "HEAD").stdout.strip()
    if ab == (0, 0):
        print("nothing to repair: " + _fmt_ab(ab))
        return 0

    if ab is not None and ab[1] == 0:
        print("nothing diverged; plain push")
        push = _git(home, "push", remote, branch)
    else:
        push = _git(home, "push", f"--force-with-lease={branch}:{upstream}", remote, branch)
    _git(home, "fetch", remote)
    ab = _ahead_behind(home, branch, upstream)
    if push.returncode != 0:
        low = push.stderr.lower()
        result = "refused" if ("stale info" in low or "[rejected]" in low or "non-fast-forward" in low) else "error"
        _write_status(home, result, push.stderr, sha, ab)
        print(f"push failed ({result}): {push.stderr.strip()[-300:]}", file=sys.stderr)
        print(_fmt_ab(ab))
        return EXIT_ERROR
    _write_status(home, "ok", "", sha, ab)
    print("repaired: " + _fmt_ab(ab))
    return 0


def _fail(msg, code):
    print(f"refusing: {msg}", file=sys.stderr)
    return code


def _status_result(home):
    """-> the status file's `result` (context only), or "absent" / "unreadable"."""
    p = Path(home) / STATUS_NAME
    if not p.exists():
        return "absent"
    try:
        doc = json.loads(p.read_text(encoding="utf-8"))
        return str(doc.get("result")) if isinstance(doc, dict) and "result" in doc else "unreadable"
    except (OSError, ValueError):
        return "unreadable"


def _take_drainer_lock(home):
    """Non-blocking exclusive flock on the worker's drainer lock -> (fd, None) when held (fd None when there is no
    .pending directory: no worker has run here, and nothing is created), (None, "busy") when another process holds
    it, (None, "<reason>") when the lock file cannot be opened (a symlink planted there, a permission error).  A
    courtesy only (do not squash in the middle of an active drain): the sync snapshot path commits without it, so
    correctness rests on the compare-and-swap, not on this."""
    path = Path(home) / DRAINER_LOCK_REL
    if not path.parent.is_dir():
        return None, None
    try:
        fd = os.open(str(path), os.O_RDWR | os.O_CREAT | os.O_NOFOLLOW, 0o600)  # constant flags, no O_TRUNC (#4380)
    except OSError as e:
        return None, f"cannot open the snapshot drainer lock {path}: {e.strerror or e}"
    if fcntl is None:
        return fd, None
    try:
        fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        os.close(fd)
        return None, "busy"
    return fd, None


def _pack_size(home, new, upstream_sha):
    """Bytes of the pack `git push` would send for new..upstream (counted from the stream, never written)."""
    p = subprocess.Popen(["git", "pack-objects", "--revs", "--stdout", "-q"], cwd=home, stdin=subprocess.PIPE,
                         stdout=subprocess.PIPE, stderr=subprocess.DEVNULL)
    p.stdin.write(f"{new}\n^{upstream_sha}\n".encode())
    p.stdin.close()
    n = 0
    while True:
        chunk = p.stdout.read(1 << 20)
        if not chunk:
            break
        n += len(chunk)
    return n if p.wait() == 0 else None


def cmd_squash(home, max_blob_bytes, dry_run) -> int:
    branch = _branch(home)
    if branch is None:
        return _fail("HEAD is not on a branch", EXIT_ERROR)
    full = _git(home, "rev-parse", "--symbolic-full-name", "@{u}")
    upstream = full.stdout.strip()
    if full.returncode != 0 or not upstream.startswith("refs/remotes/"):
        return _fail(f"branch {branch} has no upstream that is a remote-tracking ref", EXIT_ERROR)

    fd, why = _take_drainer_lock(home)
    if why == "busy":
        return _fail("another process holds the snapshot drainer lock (a drain is running); try again later", EXIT_BUSY)
    if why:
        return _fail(why, EXIT_ERROR)
    try:
        # OLD and the upstream are read ONCE here; everything below uses these values.
        old = _git(home, "rev-parse", "--verify", "-q", f"refs/heads/{branch}^{{commit}}").stdout.strip()
        up = _git(home, "rev-parse", "--verify", "-q", f"{upstream}^{{commit}}").stdout.strip()
        if not old or not up:
            return _fail("could not read the branch or its upstream", EXIT_ERROR)
        ab = _ahead_behind(home, old, up)
        if ab is None:
            return _fail("could not compute ahead/behind", EXIT_ERROR)
        ahead, behind = ab
        # One condition, not two: "the upstream is an ancestor of OLD" holds exactly when nothing is behind (an
        # upstream with no shared history, or one that moved on, counts its own commits as behind).
        if _git(home, "merge-base", "--is-ancestor", up, old).returncode != 0:
            return _fail(f"the upstream is not an ancestor of {branch} (behind {behind}): use --repair first",
                         EXIT_NON_TWIN)
        if ahead == 0:
            print("nothing to squash: " + _fmt_ab(ab))
            return 0
        print(f"{STATUS_NAME} result (context only): {_status_result(home)}")
        try:
            if not _big_blobs(home, max_blob_bytes, [f"{up}..{old}"]):
                return _fail("no oversize blob in the unpushed commits: nothing this mode fixes", EXIT_NOT_SIZE)
            lt = _git(home, "ls-tree", "-r", "-l", old)
            if lt.returncode != 0:
                return _fail(f"git ls-tree failed: {lt.stderr.strip()}", EXIT_ERROR)
        except RuntimeError as e:
            return _fail(str(e), EXIT_ERROR)
        live = []
        for ln in lt.stdout.splitlines():
            meta, _, path = ln.partition("\t")
            f = meta.split()
            if len(f) == 4 and f[1] == "blob" and f[3].isdigit() and int(f[3]) > max_blob_bytes:
                live.append(f"{path} ({f[3]} bytes)")
        if live:
            return _fail(f"blob(s) over {max_blob_bytes} bytes live in the current tree, squashing would not help: "
                         + "; ".join(live), EXIT_OVERSIZE)

        # #5039: when the upstream still tracks the single knowledge.sql and the tip holds the split layout, the
        # squash keeps the transition's shape: a layout-only commit L cut from the upstream's own dump comes first,
        # the squash commit sits on L. Otherwise (the upstream is split, or nothing is split) nothing changes.
        import engram_backup  # lazy: src/engram is on sys.path (above)

        def runner(*args, input=None, **_kw):
            return _git(home, *args, input_=input)

        try:
            need_layout = engram_backup.rev_tracks_single_dump(runner, up)
            if need_layout:
                # a failed read must refuse, never fall back to a one-commit squash (#5039)
                tip = _git(home, "ls-tree", "--name-only", old, "--",
                           f"{engram_backup.SPLIT_DIR_NAME}/{engram_backup.SPLIT_MANIFEST_NAME}")
                if tip.returncode != 0:
                    raise RuntimeError(f"git ls-tree {old[:12]} failed: {str(tip.stderr).strip()}")
                need_layout = bool(str(tip.stdout).strip())
        except RuntimeError as e:
            return _fail(str(e), EXIT_ERROR)

        stamp = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
        kept = f"{KEPT_REF_PREFIX}{stamp}"
        if dry_run:
            plan = f"would write {kept} and squash {up[:8]}..{old[:8]} into one commit"
            if need_layout:
                plan = (f"would write {kept}, make a layout-only commit on {up[:8]} (knowledge.sql.d cut from the "
                        f"knowledge.sql committed at {up[:8]}, content unchanged), then squash "
                        f"{up[:8]}..{old[:8]} into one commit on top of it")
            print(f"dry run: branch {branch}, upstream {upstream}, ahead {ahead}, old tip {old}; {plan}")
            return 0

        zero = "0" * len(old)
        r = _git(home, "update-ref", kept, old, zero)
        if r.returncode != 0:
            return _fail(f"could not write {kept}: {r.stderr.strip()}", EXIT_ERROR)

        def drop_kept():
            _git(home, "update-ref", "-d", kept, old)

        layout = None
        if need_layout:
            built = engram_backup.build_layout_commit(runner, home, up)
            if not built["ok"]:
                drop_kept()
                return _fail(f"layout commit failed: {built['reason']}; nothing changed", EXIT_ERROR)
            layout = built["sha"]
        base = layout or up

        msg = (f"squash unpushed: {ahead} commits into one\n\n"
               f"engram --squash-unpushed: squashed {ahead} commits {up[:8]}..{old[:8]} into one commit with the "
               f"same tree; the old tip is kept at {kept}. Part of #5017.\n")
        if layout:
            msg += (f"The layout-only commit {layout[:8]} (knowledge.sql.d cut from the knowledge.sql of "
                    f"{up[:8]}, content unchanged) comes first.\n")
        ct = _git(home, "commit-tree", f"{old}^{{tree}}", "-p", base, "-F", "-", input_=msg)
        new = ct.stdout.strip()
        if ct.returncode != 0 or not new:
            drop_kept()
            return _fail(f"git commit-tree failed: {ct.stderr.strip()}", EXIT_ERROR)

        sw = _git(home, "update-ref", "-m", "engram: squash unpushed (#5017)", f"refs/heads/{branch}", new, old)
        if sw.returncode != 0:
            drop_kept()
            now = _git(home, "rev-parse", "--verify", "-q", f"refs/heads/{branch}").stdout.strip()
            if now and now != old:
                return _fail("the branch moved during the squash; nothing changed; run it again", EXIT_RACED)
            return _fail(f"the branch update was refused: {sw.stderr.strip()}", EXIT_ERROR)

        # Past the swap: a failure below is a bug.  Print everything and do NOT move the branch back.
        problems = []
        # The branch may already have moved PAST new (a save committed on top right after the swap): that is
        # fine, so the check is "new is on the branch", not "the branch is new".
        if _git(home, "merge-base", "--is-ancestor", new, f"refs/heads/{branch}").returncode != 0:
            problems.append("the new commit is not on the branch")
        if _git(home, "rev-parse", f"{new}^{{tree}}").stdout.strip() != _git(home, "rev-parse", f"{old}^{{tree}}").stdout.strip():
            problems.append("tree differs from the old tip's")
        if _git(home, "rev-parse", f"{new}^").stdout.strip() != base:
            problems.append("parent is not the " + ("layout commit" if layout else "upstream"))
        if layout:
            try:
                if _git(home, "rev-parse", f"{layout}^").stdout.strip() != up:
                    problems.append("the layout commit's parent is not the upstream")
                if engram_backup.read_committed_dump(layout, repo_dir=home) != engram_backup.read_committed_dump(up, repo_dir=home):
                    problems.append("the layout commit's parts do not join to the upstream's knowledge.sql")
                dt = _git(home, "diff-tree", "-r", "--no-renames", "--name-only", "-z", up, layout)
                stray = [p for p in dt.stdout.split("\0") if p and p not in (".gitignore", "knowledge.sql")
                         and not p.startswith("knowledge.sql.d/")]
                if dt.returncode != 0 or stray:
                    problems.append("the layout commit changes more than the layout: " + (", ".join(stray) or dt.stderr.strip()))
            except (RuntimeError, ValueError, engram_backup.DumpJoinError) as e:
                problems.append(f"the layout commit cannot be read back: {e}")
        try:
            if _big_blobs(home, max_blob_bytes, [f"{up}..{new}"]):
                problems.append("an oversize blob is still in the unpushed commits")
        except RuntimeError as e:
            problems.append(str(e))
        if problems:
            print(f"squash verification FAILED ({'; '.join(problems)}): old tip {old}, new commit {new}, "
                  f"kept ref {kept}; the branch was NOT moved back", file=sys.stderr)
            return EXIT_ERROR
        size = _pack_size(home, new, up)
        if layout:
            print(f"layout-only commit {layout} (knowledge.sql.d, cut from the knowledge.sql of {up[:8]}) is its parent")
        print(f"squashed {ahead} commits into {new}")
        print(f"kept the old tip at {kept} ({old})")
        print(f"the next push sends a pack of {size if size is not None else 'unknown'} bytes")
        print("the worker's push has a time limit (300 s); if the next push is recorded as 'timeout', "
              f"push once by hand: git -C {home} push origin HEAD")
        return 0
    finally:
        if fd is not None:
            os.close(fd)


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="Read or explicitly repair a diverged off-disk backup remote (#4205).")
    g = ap.add_mutually_exclusive_group(required=True)
    g.add_argument("--status", action="store_true", help="print the push status file and live ahead/behind")
    g.add_argument("--repair", action="store_true", help="force-push with lease, only if every check passes")
    g.add_argument("--squash-unpushed", action="store_true", dest="squash",
                   help="squash the unpushed commits into one (local refs only; refuses unless one holds an oversize blob)")
    ap.add_argument("--dry-run", action="store_true", help="with --squash-unpushed: print the plan and stop")
    ap.add_argument("--home", help="ENGRAM home (default: $ENGRAM_HOME, else ~/.engram)")
    ap.add_argument("--max-blob-bytes", type=int, default=DEFAULT_MAX_BLOB_BYTES,
                    help="refuse when a tracked blob is larger than this (default 100 MB)")
    args = ap.parse_args(argv)
    if args.dry_run and not args.squash:
        ap.error("--dry-run only applies to --squash-unpushed")
    home = args.home or str(owner_read.engram_home())
    if not (Path(home) / ".git").exists():
        print(f"not a git repository: {home}", file=sys.stderr)
        return EXIT_ERROR
    if args.squash:
        return cmd_squash(home, args.max_blob_bytes, args.dry_run)
    return cmd_status(home) if args.status else cmd_repair(home, args.max_blob_bytes)


if __name__ == "__main__":
    sys.exit(main())
