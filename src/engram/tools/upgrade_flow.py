#!/usr/bin/env python3
"""upgrade_flow.py -- the upgrade log and the fixed checks of one upgrade window (#5318).

    upgrade_flow.py open-log                 before the rebuild: record the installed build and the
                                             owner unit's restart count
    upgrade_flow.py checks --step <step>     record the step; at after-verify also write the one
                                             {from_build, to_build, at} line and check
                                             <home>/snapshots

One log file per window, <home>/upgrade-logs/window-NNNNNN.jsonl, one JSON object per line, each with
its `step`. A window ends at an after-verify `checks` that passes. `checks` also works with no window
(the first upgrade onto this tool): from_build and the restart count before are then "unknown".
open-log does not treat a window with no `open` record as open: it starts the next one.

The tool sends no signal, restarts nothing, opens no store and changes no permission.

"The installed build" is the manifest of the tree THIS file was shipped in, never an environment
variable or a checkout. The build identity reader, the restart-count read and the snapshot directory
check are the owner's, the session probe's and the publisher's own.

Exit codes: 0 ok; 1 BLOCK (the first output line is the action); 2 usage (unknown step, relative
ENGRAM_HOME); 3 the log could not be read or written; 4 open-log recorded nothing because a window is
already open. Stdlib only.
"""

from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import shlex
import sys
import time
from pathlib import Path

STEPS = ("before-rebuild", "after-rebuild", "before-reconnect", "before-owner-restart", "after-verify")
FINAL_STEP = STEPS[-1]
LOG_DIRNAME = "upgrade-logs"
UNKNOWN = "unknown"
EXIT_OK, EXIT_BLOCK, EXIT_USAGE, EXIT_LOG, EXIT_ALREADY_OPEN = 0, 1, 2, 3, 4

_LOG_NAME = re.compile(r"window-([0-9]{6,})\.jsonl")
_UNIT_BUDGET_S = 10.0
_LINE_CAP = 300

# tools/ sits directly under the tree root in both layouts (src/engram/ and the installed plugin).
_TOOL_ROOT = Path(__file__).resolve().parent.parent
if str(_TOOL_ROOT) not in sys.path:
    sys.path.append(str(_TOOL_ROOT))


class LogError(Exception):
    pass


def _short(text, limit: int = _LINE_CAP) -> str:
    """One printable line of at most `limit` characters."""
    text = "".join(c if c.isprintable() else "?" for c in str(text))
    return text if len(text) <= limit else text[: limit - 3] + "..."


def _now() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# -- what is read from the install ---------------------------------------------------------------


def _shaped_build(value):
    """The well-formed identity tokens of `value`, or "unknown"."""
    try:
        import engram_build_identity as identity
        return identity.shape_identity(value) or UNKNOWN
    except (Exception, SystemExit):  # noqa: BLE001
        return UNKNOWN


def installed_build():
    try:
        import engram_build_identity as identity
        return identity.read_manifest_identity(_TOOL_ROOT) or UNKNOWN
    except (Exception, SystemExit):  # noqa: BLE001
        return UNKNOWN


def _count(value):
    return value if isinstance(value, int) and not isinstance(value, bool) and value >= 0 else UNKNOWN


def restart_count(home: Path):
    """The owner unit's NRestarts by the session probe's read, or "unknown" (never 0 for no unit)."""
    hooks = _TOOL_ROOT / "hooks"
    if (hooks / "claude").is_dir():  # source checkout
        hooks = hooks / "claude"
    try:
        if str(hooks) not in sys.path:
            sys.path.append(str(hooks))
        import _session_probe as probe
        unit = probe._unit_state(probe._Fire(time.monotonic() + _UNIT_BUDGET_S, time.monotonic), home, _TOOL_ROOT)
    except (Exception, SystemExit):  # noqa: BLE001
        return UNKNOWN
    return UNKNOWN if unit is None else _count(unit[0])


def snapshot_verdict(home: Path):
    """-> None when the publisher would accept <home>/snapshots, else (reason, detail, action).

    Which destination the directory is comes from the publisher's own plan_from_home: the shared
    publish directory when the config names it (judged by the shared rules, never created by the
    publisher), else the own view's (created at 0700 when absent, so absent passes). Anything that
    cannot be told is a refusal."""
    path = home / "snapshots"
    try:
        if not home.is_dir():
            return _cannot_check(path, f"the ENGRAM home {home} is not a directory this user can read")
        import engram_snapshot_publish as publish
        import engram_snapshot_views as views
        plan = views.plan_from_home(home)
        if plan.shared is not None and views._same_path(plan.shared.dir, str(path)):
            cfg, spec = plan.shared, publish.SHARED_DEST
        else:
            try:
                os.lstat(path)
            except FileNotFoundError:
                return None
            except OSError:
                pass  # the publisher's check names it
            if plan.own_state == "off_config_invalid":
                reason, _, detail = plan.off_reason.partition(": ")
                return reason, detail, (f"fix snapshot_publish in {shlex.quote(str(home / 'config.json'))} "
                                        "(next line says what is wrong)")
            cfg = publish.PublishConfig(enabled=True, dir=str(path), reader_group=None, view="own")
            spec = publish.OWN_DEST
        result = publish.check_destination(cfg, spec)
        if result.ok is True:
            return None
        reason = str(result.reason)  # a None reason must not read as a pass
        if reason == "group_unknown":
            action = (f"create the group {shlex.quote(str(cfg.reader_group))}, or fix snapshot_publish.reader_group "
                      f"in {shlex.quote(str(home / 'config.json'))}")
        else:
            action = _block_action(cfg, spec, reason, publish)
        return reason, str(result.detail), action
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        return _cannot_check(path, f"{type(exc).__name__}: {exc}")


def _cannot_check(path: Path, detail: str):
    return "check_unavailable", detail, f"find why {shlex.quote(str(path))} cannot be checked (next line)"


def _block_action(cfg, spec, reason: str, publish) -> str:
    quoted = shlex.quote(cfg.dir)
    shared = spec is publish.SHARED_DEST
    if reason == "dir_wrong_mode":
        # symbolic: a numeric mode leaves a directory's setgid bit in place under GNU chmod
        bits = "u=rwx,g=rx,o=,u-s,-t" if shared else "u=rwx,go=,ug-s,-t"
        return f"run: chmod {bits} {quoted}"
    if reason.startswith("dest_"):
        return f"move {shlex.quote(os.path.join(cfg.dir, spec.dest_name))} aside"
    if shared:
        return (f"make {quoted} what the shared publish config needs: a real directory, owned by you, "
                f"group {shlex.quote(str(cfg.reader_group))}, mode 750 (next line says what is wrong)")
    return f"make {quoted} a real directory, owned by you, mode 700 (next line says what is wrong)"


# -- the log -------------------------------------------------------------------------------------


def latest_log(home: Path):
    """-> (path or None, number, records). Unparseable lines are skipped; an unreadable log raises."""
    directory = home / LOG_DIRNAME
    try:
        names = os.listdir(directory)
    except FileNotFoundError:
        return None, 0, []
    except OSError as exc:
        raise LogError(f"cannot list {directory}: {type(exc).__name__}") from exc
    numbered = [(int(m.group(1)), name) for name in names if (m := _LOG_NAME.fullmatch(name))]
    if not numbered:
        return None, 0, []
    number, name = max(numbered)
    path = directory / name
    try:
        from engram_regular_io import read_regular_text_strict
        text = read_regular_text_strict(path, encoding="utf-8")
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        raise LogError(f"cannot read {path}: {type(exc).__name__}") from exc
    records = []
    for line in text.split("\n"):
        try:
            record = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(record, dict) and record.get("step") in STEPS:
            records.append(record)
    return path, number, records


def _is_closed(records) -> bool:
    return any(r.get("step") == FINAL_STEP and r.get("event") == "check" and r.get("verdict") == "pass"
               for r in records)


def _new_log(home: Path, number: int) -> Path:
    directory = home / LOG_DIRNAME
    try:
        os.mkdir(directory, 0o700)
    except FileExistsError:
        pass
    except OSError as exc:
        raise LogError(f"cannot create {directory}: {type(exc).__name__}") from exc
    return directory / f"window-{number + 1:06d}.jsonl"


def append(path: Path, records) -> None:
    try:
        from engram_regular_io import append_regular_line, read_regular_text_strict
        text = "\n".join(json.dumps(r, sort_keys=True) for r in records)
        try:
            if not read_regular_text_strict(path, encoding="utf-8").endswith("\n"):
                text = "\n" + text  # a torn last line must not swallow this record
        except FileNotFoundError:
            pass
        append_regular_line(path, text)
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        raise LogError(f"cannot write {path}: {type(exc).__name__}") from exc


def _log_error(exc: LogError) -> None:
    print(_short(f"upgrade_flow: log-error: {exc}"), file=sys.stderr)


# -- the two subcommands -------------------------------------------------------------------------


def open_log(home: Path) -> int:
    try:
        path, number, records = latest_log(home)
        # a window that a middle step made on its own has no `open` record: nothing in it to keep
        if not _is_closed(records) and any(r.get("event") == "open" for r in records):
            since = records[0].get("at")
            print(_short(f"an upgrade window is already open (since {since}); nothing recorded"))
            print(_short(f"log: {path}"))
            # not cut: a cut path would name another file
            # a rename keeps the record; the new name is not one latest_log reads
            aside = f"{path}.abandoned-{datetime.datetime.now(datetime.timezone.utc):%Y%m%dT%H%M%SZ}"
            print(f"if that window was abandoned, run: mv -n {shlex.quote(str(path))} {shlex.quote(aside)}; "
                  "then run open-log again")
            return EXIT_ALREADY_OPEN
        build, count = installed_build(), restart_count(home)
        # A never-opened, unclosed window that logged the installed build: this may be a re-run after its
        # rebuild or the next upgrade after it was never verified. The data cannot tell which, so
        # "unknown" is chosen over a possibly false "before" value.
        if records and not _is_closed(records) and (
                build == UNKNOWN or any(_shaped_build(r.get("build")) == build for r in records)):
            build, count = UNKNOWN, UNKNOWN
        path = _new_log(home, number)
        append(path, [{"step": STEPS[0], "event": "open", "at": _now(), "from_build": build,
                       "nrestarts": count}])
    except LogError as exc:
        _log_error(exc)
        return EXIT_LOG
    print(_short(f"upgrade window opened: build {_show_build(build)}, owner unit restarts {count}"))
    print(_short(f"log: {path}"))
    return EXIT_OK


def _show_build(build) -> str:
    if build == UNKNOWN:
        return UNKNOWN
    return "+".join(build[k] for k in ("build_stamp", "build_commit") if k in build)


def _restart_line(before, after) -> str:
    line = f"owner unit restarts: before {before}, after {after}"
    if UNKNOWN not in (before, after):
        if after > before:
            line += f" -- INCREASED by {after - before}; read the owner's journal"
        elif after < before:
            line += " -- the counter was reset, so restarts in the window are unknown"
    return line


def checks(home: Path, step: str) -> int:
    final = step == FINAL_STEP
    verdict = snapshot_verdict(home) if final else None
    reason, detail, action = verdict if verdict else (None, "", "")
    build, after = installed_build(), restart_count(home)
    before, from_build, log_path, error = UNKNOWN, UNKNOWN, None, None
    try:
        path, number, records = latest_log(home)
        if path is not None and _is_closed(records):
            done = [r for r in records if r.get("event") == "transition"]
            if build == UNKNOWN or not done or _shaped_build(done[0].get("to_build")) != build:
                path, records = None, []  # a later upgrade that skipped open-log
        if path is None:
            path = _new_log(home, number)
        opened = next((r for r in records if r.get("event") == "open"), {})
        before, from_build = _count(opened.get("nrestarts")), _shaped_build(opened.get("from_build"))
        new = []
        if final and not any(r.get("event") == "transition" for r in records):
            new.append({"step": step, "event": "transition", "from_build": from_build, "to_build": build,
                        "at": _now()})
        check = {"step": step, "event": "check", "at": _now(), "build": build, "nrestarts": after}
        if final:
            check["verdict"] = "pass" if reason is None else "block"
            if reason is not None:
                check["reason"] = reason
        append(path, new + [check])
        log_path = path
    except LogError as exc:
        error = exc

    if reason is not None:
        # not cut short: a cut path would be a wrong command
        print(_short(f"BLOCK: {action}; then run checks --step {FINAL_STEP} again", 4096))
        print(_short(f"why: {reason}: {detail}"))
    else:
        outcome = "ok" if error is None else "log not written"
        print(f"upgrade checks ({step}): {outcome}")
        if final:
            print("snapshots directory: ok")
    print(_short(f"build: {_show_build(from_build)} -> {_show_build(build)}"))
    print(_restart_line(before, after))
    if log_path is not None:
        print(_short(f"log: {log_path}"))
    if error is not None:
        _log_error(error)
    if reason is not None:
        return EXIT_BLOCK
    return EXIT_LOG if error is not None else EXIT_OK


def main(argv=None) -> int:
    ap = argparse.ArgumentParser(description="The upgrade log and the fixed checks of one upgrade window.")
    sub = ap.add_subparsers(dest="command", required=True)
    sub.add_parser("open-log", help="before the rebuild")
    check = sub.add_parser("checks", help="record a step; at after-verify, check and close the window")
    check.add_argument("--step", required=True, help=", ".join(STEPS))
    args = ap.parse_args(argv)
    if args.command == "checks" and args.step not in STEPS:
        print(_short(f"upgrade_flow: unknown-step: {args.step!r} is not one of {', '.join(STEPS)}"),
              file=sys.stderr)
        return EXIT_USAGE
    try:
        from tools import _owner_read
        home = _owner_read.engram_home()
    except (Exception, SystemExit) as exc:  # noqa: BLE001
        print(_short(f"upgrade_flow: cannot resolve the ENGRAM home: {type(exc).__name__}: {exc}"),
              file=sys.stderr)
        return EXIT_USAGE
    return open_log(home) if args.command == "open-log" else checks(home, args.step)


if __name__ == "__main__":
    sys.exit(main())
