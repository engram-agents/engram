#!/usr/bin/env python3
"""viz_upgrade_check: would the viz server start with this config after the upgrade? (engram#5246)

It only reads. It changes nothing, starts no service, opens no store and never runs sudo. It reads
the viz config, the service definition (systemd unit text or launchd plist), this seat's
config.json and the snapshot root's directory listing; when it finds neither a config nor a
service definition, also the process list (one `ps`).

It answers with one state:

    none     no service definition, no viz config, no viz.server process       exit 0
    ready    the config has no 'db', and 'default' and the root fit together   exit 0
    single   repair needed; this seat's account, no other seat named           exit 1
    shared   repair needed; other seats named, or another (or unseen) account  exit 1
    unknown  something needed could not be read or parsed                      exit 3

Wrong usage is exit 2. Then it prints two lists, "I do" (for the agent) and "You do" (one block a
human can paste). The rules mirror viz/agents.py; tests/test_viz_upgrade_check.py starts the
real server against the same fixtures so that the two cannot drift apart.
"""

from __future__ import annotations

import argparse
import json
import os
import plistlib
import pwd
import re
import shlex
import stat
import subprocess
import sys

GROUP = "engram-viz"
USER_UNIT = "~/.config/systemd/user/engram-viz-user.service"
SYSTEM_UNIT = "/etc/systemd/system/engram-viz.service"
LAUNCH_AGENT = "~/Library/LaunchAgents/com.engram.viz-server.plist"
LINUX_CONFIG = "/etc/engram-viz/agents.json"
SYSTEM_UNIT_DIRS = ("/etc/systemd/system/", "/usr/lib/systemd/system/", "/lib/systemd/system/",
                    "/run/systemd/system/", "/Library/LaunchDaemons/")
EXIT = {"none": 0, "ready": 0, "single": 1, "shared": 1, "unknown": 3}
PS_COMMAND = "ps -axo user=,command= | grep '[v]iz\\.server'"
VIZ_OPTIONS = ("--port", "--snapshot-root", "--db", "--config", "--bind", "--no-autodetect",
               "--access-log")
ACCOUNT_RE = re.compile(r"[A-Za-z_][A-Za-z0-9._-]{0,63}\$?")
SYSTEM_SERVICE = "engram-viz.service"
# The page account's own install (the link its setup script made), expanded by the shell the
# human pastes into.
PAGE_SETUP = '"$HOME/.local/bin/engram-viz-setup"'
PS_ARGV = ("ps", "-A", "-ww", "-o", "user=,command=")
PAGE_PROCESS = re.compile(
    r"\s-m\s+(?:engram\.)?viz\.server(?:\s|$)|(?i:python)\S*\s(?:.*[\s/])?"
    r"(?:viz/server\.py|viz_server\.py)(?:\s|$)")
# Never given to chown or chmod, whatever a service file names.
SHARED_DIRS = ("/", "/tmp", "/var", "/srv", "/home", "/Users", "/etc", "/usr", "/private",
               "/private/tmp", "/private/var")

# The tree this file ships in: <tree>/tools/<this file>, in the source and the installed layout.
_TREE = os.path.dirname(os.path.dirname(os.path.realpath(__file__)))


class Unreadable(Exception):
    """Something needed could not be read or parsed. `command` settles it, read-only."""

    def __init__(self, why: str, command: str = PS_COMMAND):
        super().__init__(why)
        self.why = why
        self.command = command


def _runtime(name: str):
    """A module that ships in this tree (or under $CLAUDE_PLUGIN_ROOT)."""
    import importlib

    for root in (_TREE, os.environ.get("CLAUDE_PLUGIN_ROOT")):
        if root and root not in sys.path:
            sys.path.append(root)
    return importlib.import_module(name)


def _shown(text) -> str:
    """Text safe for one line of output: a name or path cannot start a new line or a new color."""
    text = str(text)
    return text if text.isprintable() else repr(text)


def _in_command(path: str) -> bool:
    return path.isprintable()


def _stat(path: str, what: str):
    """os.stat, None when absent. Anything else that fails is not "absent"."""
    try:
        return os.stat(path)
    except (FileNotFoundError, NotADirectoryError):
        return None
    except (OSError, ValueError) as exc:
        raise Unreadable(f"cannot stat the {what} {_shown(path)}: {type(exc).__name__}",
                         _cat(path))


def _cat(path: str) -> str:
    return f"sudo cat {shlex.quote(path)}" if _in_command(path) else PS_COMMAND


def _without_sudo(command: str, home) -> str:
    """The seat controls what is under its own home, so nothing there is read as root."""
    if not home or not command.startswith("sudo cat "):
        return command
    path = shlex.split(command)[2]
    inside = (os.path.abspath(path).startswith(os.path.abspath(home) + os.sep)
              or os.path.realpath(os.path.dirname(path)).startswith(os.path.realpath(home)))
    return f"ls -l {shlex.quote(path)} && cat {shlex.quote(path)}" if inside else command


def _read_bytes(path: str, what: str) -> bytes:
    info = _stat(path, what)
    if info is None or not stat.S_ISREG(info.st_mode):
        raise Unreadable(f"the {what} {_shown(path)} is not a regular file", _cat(path))
    try:
        with open(path, "rb") as f:
            return f.read()
    except OSError as exc:
        raise Unreadable(f"cannot read the {what} {_shown(path)}: {type(exc).__name__}",
                         _cat(path))


def _uid_of(account: str):
    try:
        return int(account) if account.isdigit() else pwd.getpwnam(account).pw_uid
    except (KeyError, ValueError, OverflowError):
        return None


def _name_of(uid):
    try:
        name = pwd.getpwuid(uid).pw_name
    except (KeyError, TypeError, OverflowError):
        return None
    return name if ACCOUNT_RE.fullmatch(name) else None


# --- the service definition -------------------------------------------------------------------


def _systemd_lines(text: str):
    """(key, value) of the [Service] section, with continuation lines joined."""
    section, pending = "", ""
    for raw in text.splitlines():
        line = pending + raw.strip()
        pending = ""
        if line.startswith(("#", ";")):
            continue
        if line.endswith("\\"):
            pending = line[:-1] + " "
            continue
        if line.startswith("["):
            section = line
        elif section == "[Service]" and "=" in line:
            key, value = line.split("=", 1)
            yield key.strip(), value.strip()


def _systemd_definition(path: str, dropins: str):
    texts = [_read_bytes(path, "service file").decode("utf-8")]
    if _stat(dropins, "drop-in directory") is not None:
        try:
            names = sorted(n for n in os.listdir(dropins) if n.endswith(".conf"))
        except OSError as exc:
            raise Unreadable(f"cannot list {_shown(dropins)}: {type(exc).__name__}", _cat(path))
        texts += [_read_bytes(os.path.join(dropins, n), "drop-in").decode("utf-8")
                  for n in names]
    execs, user, workdir, from_dropin = [], None, None, False
    for number, text in enumerate(texts):
        for key, value in _systemd_lines(text):
            if key == "ExecStart":
                execs = execs + [value] if value else []
                from_dropin = number > 0
            elif key == "User":
                user = value or None
            elif key == "WorkingDirectory":
                workdir = value.lstrip("-") or None
    if len(execs) != 1:
        raise Unreadable(f"{_shown(path)} does not have exactly one ExecStart", _cat(path))
    return shlex.split(execs[0]), user, workdir, dropins if from_dropin else None


def read_service(path: str, modules=("viz.server",), dropins=None) -> dict:
    """What the service definition at `path` runs: its viz options (as written), account, cwd.

    systemd drop-ins are read from `dropins`, by default `<path>.d`. "dropin" in the result is
    that directory when the ExecStart in force comes from it."""
    data = _read_bytes(path, "service file")
    plist = data.startswith(b"bplist") or data.lstrip().startswith(b"<")
    dropin = None
    try:
        if plist:
            doc = plistlib.loads(data)
            argv = [str(a) for a in doc["ProgramArguments"]]
            user, workdir = doc.get("UserName"), doc.get("WorkingDirectory")
        else:
            argv, user, workdir, dropin = _systemd_definition(path, dropins or path + ".d")
    except Unreadable:
        raise
    except Exception as exc:
        raise Unreadable(f"cannot parse {_shown(path)}: {type(exc).__name__}", _cat(path))

    start = None
    for i, word in enumerate(argv):
        if word in modules and i and argv[i - 1] == "-m":
            start = i + 1
            break
        if any(word.endswith("/" + m.replace(".", "/") + ".py") for m in modules):
            start = i + 1
            break
    if start is None:
        raise Unreadable(f"{_shown(path)} does not visibly run {modules[0]}", _cat(path))

    options, rest = {}, argv[start:]
    while rest:
        word = rest.pop(0)
        name, eq, value = word.partition("=")
        matches = [o for o in VIZ_OPTIONS if o == name] or [
            o for o in VIZ_OPTIONS if len(name) > 2 and o.startswith(name)]
        if len(matches) != 1:
            raise Unreadable(f"{_shown(path)} passes an argument I do not know: {_shown(word)}",
                             _cat(path))
        if matches[0] == "--no-autodetect":
            options[matches[0]] = True
            continue
        if not eq:
            if not rest:
                raise Unreadable(f"{_shown(path)}: {name} has no value", _cat(path))
            value = rest.pop(0)
        options[matches[0]] = value

    system = os.path.abspath(path).startswith(SYSTEM_UNIT_DIRS)
    if user:
        uid = _uid_of(str(user))
    elif system:
        uid = 0
    elif os.path.abspath(path).startswith("/Library/LaunchAgents/"):
        uid = None
    else:
        uid = os.stat(path).st_uid
    return {"path": path, "plist": plist, "options": options, "uid": uid, "system": system,
            "workdir": workdir, "dropin": dropin}


def _service_path(value: str, service: dict) -> str:
    """A path option as the server will see it: specifiers refused, relative to its cwd."""
    if "%h" in value and service["uid"] == os.geteuid():
        value = value.replace("%h", os.path.expanduser("~"))
    if "$" in value or "%" in value:
        raise Unreadable(f"{_shown(service['path'])} uses a variable in a path: {_shown(value)}",
                         _cat(service["path"]))
    return value


def _absolute(value: str, service) -> str:
    if not os.path.isabs(value) and service and service["workdir"]:
        value = os.path.join(service["workdir"], value)
    return os.path.abspath(value)


# --- the inputs --------------------------------------------------------------------------------


def _own_name(home: str) -> str:
    path = os.path.join(home, "config.json")
    if _stat(path, "seat config") is None:
        return ""
    try:
        name = json.loads(_read_bytes(path, "seat config")).get("agent_name", "")
    except (ValueError, AttributeError):
        raise Unreadable(f"cannot parse {_shown(path)}", _cat(path))
    return name if isinstance(name, str) else ""


def _load_viz_config(path: str) -> dict:
    try:
        cfg = json.loads(_read_bytes(path, "viz config").decode("utf-8"))
    except ValueError:
        raise Unreadable(f"the viz config {_shown(path)} is not valid JSON", _cat(path))
    agents = cfg.get("agents", []) if isinstance(cfg, dict) else None
    good = (isinstance(agents, list)
            and all(isinstance(a, dict) and isinstance(a.get("name", ""), str) for a in agents)
            and isinstance(cfg.get("default") or "", str)
            and isinstance(cfg.get("exclude", []), list)
            and all(isinstance(n, str) for n in cfg.get("exclude", [])))
    if not good:
        raise Unreadable(f"the viz config {_shown(path)} does not have the expected shape",
                         _cat(path))
    return cfg


def _seats(root: str, uid):
    """(seat directory names, None) or (None, (reason, detail)) for a refused root."""
    reader = _runtime("viz.data.snapshot_reader")
    command = f"ls -ld {shlex.quote(root)}" if _in_command(root) else PS_COMMAND
    try:
        os.lstat(root)
    except (FileNotFoundError, NotADirectoryError):
        pass
    except OSError as exc:
        raise Unreadable(f"cannot stat the snapshot root {_shown(root)}: {type(exc).__name__}",
                         command)
    try:
        return {s.name for s in reader.list_seats(root, uid=uid)}, None
    except reader.Refused as exc:
        if "PermissionError" in exc.detail:
            raise Unreadable(f"cannot read the snapshot root: {_shown(exc.detail)}", command)
        return None, (exc.reason, exc.detail)
    except OSError as exc:
        raise Unreadable(f"cannot list the snapshot root {_shown(root)}: {type(exc).__name__}",
                         command)


# --- the judgement -----------------------------------------------------------------------------


def _page_processes(path):
    """The process lines that run a viz server, under any account. `path` stands in for ps."""
    if path:
        text = _read_bytes(path, "process list").decode("utf-8", "replace")
    else:
        try:
            proc = subprocess.run(PS_ARGV, capture_output=True, timeout=30)
        except (OSError, subprocess.SubprocessError) as exc:
            raise Unreadable(f"cannot read the process list: {type(exc).__name__}")
        text = proc.stdout.decode("utf-8", "replace")
        if proc.returncode != 0 or not text.strip():
            raise Unreadable("cannot read the process list")
    return [line.strip() for line in text.splitlines() if PAGE_PROCESS.search(line)]


def _find_service(args):
    if args.unit:
        candidates = [args.unit]
    elif sys.platform == "darwin":
        candidates = [os.path.expanduser(LAUNCH_AGENT)]
    else:
        candidates = [os.path.expanduser(USER_UNIT), SYSTEM_UNIT]
    found = [p for p in candidates if _stat(p, "service file") is not None]
    return (found[0] if found else None), found[1:]


def evaluate(args) -> dict:
    result = {"state": "unknown", "reasons": [], "notes": [], "i_do": [], "you_do": []}
    try:
        _judge(args, result)
    except Unreadable as exc:
        result["state"] = "unknown"
        result["reasons"].append(exc.why)
        exc.command = _without_sudo(exc.command, args.home)
        result["you_do"] = [{
            "say": "I could not read everything I need. Run this and send me what it prints; "
                   "it only reads.",
            "commands": [exc.command]}]
    return result


def _judge(args, result) -> None:
    if not args.home:
        resolved = _runtime("engram_home_resolver").engram_home_or_none()
        if resolved is None:
            raise Unreadable("this seat's ENGRAM home cannot be resolved")
        args.home = str(resolved)
    # Every path that may be printed is absolute: none depends on where it is pasted.
    home = args.home = os.path.abspath(args.home)
    if args.unit:
        args.unit = os.path.abspath(args.unit)

    unit_path, others_found = _find_service(args)
    for other in others_found:
        result["notes"].append(f"a second service file exists and was not judged: {_shown(other)}")
    service = read_service(unit_path, dropins=args.dropins) if unit_path else None
    options = service["options"] if service else {}
    mac = service["plist"] if service else sys.platform == "darwin"

    if args.config:
        config_path = os.path.abspath(args.config)
    elif service:
        value = options.get("--config")
        config_path = _absolute(_service_path(value, service), service) if value else None
    else:
        config_path = os.path.join(home, "viz-agents.json") if mac else LINUX_CONFIG

    root = None
    # With --dropins (the setup script), a drop-in's ExecStart is what will run: its root, not ours.
    if args.snapshot_root and not (args.dropins and service and service["dropin"]):
        root = os.path.abspath(os.path.expanduser(args.snapshot_root))
    elif options.get("--snapshot-root"):
        value = os.path.expanduser(_service_path(options["--snapshot-root"], service))
        root = _absolute(value, service)

    cfg = None
    if config_path and _stat(config_path, "viz config") is not None:
        cfg = _load_viz_config(config_path)
    elif config_path and service:
        raise Unreadable(
            f"the viz config {_shown(config_path)} does not exist; a server given it would exit",
            f"ls -l {shlex.quote(config_path)}" if _in_command(config_path) else PS_COMMAND)
    if service is None and cfg is None:
        running = _page_processes(args.process_list)
        if not running:
            result["state"] = "none"
            result["notes"].append("I see no dashboard here; if you use one under another "
                                   "account, tell me.")
            return
        result["state"] = "unknown"
        result["reasons"] += [f"a dashboard is running that I see no service file or config "
                              f"for: {_shown(line)}" for line in running]
        result["you_do"].append({
            "say": "A dashboard is running whose service and config I cannot see: tell me whose "
                   "it is and how it is started.", "commands": []})
        return

    seats, root_refusal = None, None
    if root:
        seats, root_refusal = _seats(root, service["uid"] if service else None)

    problems = []  # (kind, sentence)
    root_undetermined = False
    if "--db" in options:
        problems.append(("unit_db", "the service passes --db, which the server refuses"))
    if root_refusal:
        problems.append(("root", f"the snapshot root is refused ({root_refusal[0]}): "
                                 f"{_shown(root_refusal[1])}"))
    agents = (cfg or {}).get("agents", [])
    default = (cfg or {}).get("default") or ""
    exclude = (cfg or {}).get("exclude", [])
    names = [a["name"] for a in agents if a.get("name")]
    if cfg is not None:
        if any("db" in a for a in agents):
            problems.append(("db", "the config has 'db' keys, which the server refuses"))
        if options.get("--no-autodetect"):
            if not agents or len(names) != len(agents):
                problems.append(("list", "--no-autodetect needs every config entry to be a named "
                                         "seat, and at least one"))
            elif default and default not in names:
                problems.append(("default", f"'default' {default!r} is not in the agents list"))
        elif default:
            if default in exclude:
                problems.append(("default", f"'default' {default!r} is also excluded"))
            elif not root and (service or args.snapshot_root):
                problems.append(("default", f"'default' {default!r} needs a seat directory, and "
                                            "the service has no snapshot root"))
            elif not root:
                root_undetermined = True
            elif seats is not None and default not in seats:
                problems.append(("default", f"'default' {default!r} has no directory in the "
                                            "snapshot root"))
    result["reasons"] = [sentence for _, sentence in problems]

    if not problems:
        if root_undetermined:
            raise Unreadable("'default' depends on the snapshot root, and I see no service "
                             "definition that says which root is used")
        result["state"] = "ready"
        return

    own = _own_name(home)
    named = set(names) | set(exclude) | ({default} if default else set())
    others = named - {own, own.lower()} if own else named
    other_account = service is None or service["uid"] != os.geteuid()
    result["state"] = "shared" if other_account or others else "single"
    if service is None:
        result["notes"].append("no service definition is visible, so the account that runs the "
                               "page is not established")

    name_re = _runtime("viz.data.snapshot_reader").NAME_RE
    for name in sorted(named | ({own} if own else set())):
        if not name_re.fullmatch(name):
            result["notes"].append(f"unusable seat name, left out of every command: {name!r}")
    plan = _Plan(result, home=home, own=own, cfg=cfg, config_path=config_path, root=root,
                 root_refusal=root_refusal, service=service, mac=mac,
                 kinds={kind for kind, _ in problems}, name_re=name_re)
    plan.shared() if result["state"] == "shared" else plan.single()


# --- the two lists -------------------------------------------------------------------------------


_REPAIR = r"""# viz-config-repair: drop 'db' keys, and 'default' unless it has a directory in the root
import json, os, stat, sys, time, errno
path = sys.argv[1]
root = sys.argv[2] if len(sys.argv) > 2 else None


def refuse(why):
    print("%s %s; nothing was changed" % (path, why))
    sys.exit(1)


# This may run as root: no link is followed, and what is read is what gets written.
if os.path.islink(path):
    refuse("is a symlink")
where = os.open(os.path.dirname(path) or ".", os.O_RDONLY)
try:
    fd = os.open(os.path.basename(path), os.O_RDWR | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=where)
except OSError as exc:
    refuse("is a symlink" if exc.errno == errno.ELOOP else "cannot be opened: %s" % exc.strerror)
info = os.fstat(fd)
if not stat.S_ISREG(info.st_mode) or info.st_nlink > 1:
    refuse("is not a plain file with one name")
config = os.fdopen(fd, "r+b")
old = config.read()
cfg = json.loads(old.decode("utf-8"))
before = json.dumps(cfg, sort_keys=True)
for entry in cfg.get("agents", []):
    entry.pop("db", None)
default = cfg.get("default")
if default and not (root and default not in cfg.get("exclude", []) and os.sep not in default
                    and os.path.isdir(os.path.join(root, default))):
    del cfg["default"]
if json.dumps(cfg, sort_keys=True) == before:
    print("nothing to change")
    sys.exit(0)
stamp = time.strftime("%Y%m%dT%H%M%SZ", time.gmtime())
count = 0
while True:
    backup = "%s.bak-%s%s" % (path, stamp, "-%d" % count if count else "")
    try:  # a new file only: never over a backup, never through a link
        copy = os.open(os.path.basename(backup), os.O_WRONLY | os.O_CREAT | os.O_EXCL
                       | os.O_NOFOLLOW, 0o600, dir_fd=where)
        break
    except FileExistsError:
        count += 1
with os.fdopen(copy, "wb") as out:
    out.write(old)
    out.flush()
    os.fchmod(out.fileno(), stat.S_IMODE(info.st_mode))
    os.utime(out.fileno(), ns=(info.st_atime_ns, info.st_mtime_ns))
config.seek(0)
config.truncate()
config.write((json.dumps(cfg, indent=2) + "\n").encode("utf-8"))
config.close()
print("changed %s; the old file is %s" % (path, backup))
if default and "default" not in cfg:
    print("dropped 'default' (seat %r)" % default)
"""


def _dedicated(path: str, seats) -> bool:
    """May this directory's owner and mode be changed? Only when it serves nothing else: not a
    system directory or anyone's home, and holding nothing but seat directories (or nothing)."""
    name_re = _runtime("viz.data.snapshot_reader").NAME_RE
    shared = list(SHARED_DIRS) + [os.path.expanduser("~")] + [p.pw_dir for p in pwd.getpwall()]
    shared = {form(d) for d in shared if os.path.isabs(d)
              for form in (os.path.normpath, os.path.realpath)}
    if {os.path.abspath(path), os.path.realpath(path)} & shared:
        return False
    try:
        with os.scandir(path) as entries:
            for entry in entries:
                if not (entry.is_dir(follow_symlinks=False) and name_re.fullmatch(entry.name)):
                    return False
                if entry.name not in seats and any(
                        not n.startswith("latest.db") for n in os.listdir(entry.path)):
                    return False
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return True


def _repair(config_path: str, root=None, sudo=False) -> str:
    argv = shlex.quote(config_path) + (" " + shlex.quote(root) if root else "")
    return f"{'sudo ' if sudo else ''}python3 -I - {argv} <<'EOF'\n{_REPAIR}EOF"


class _Plan:
    def __init__(self, result, **facts):
        self.result = result
        self.__dict__.update(facts)
        self.owner_group = "root:wheel" if self.mac else "root:root"

    def you(self, say, *commands):
        self.result["you_do"].append({"say": say, "commands": list(commands)})

    def me(self, say, *commands):
        self.result["i_do"].append({"say": say, "commands": list(commands)})

    def _restart(self):
        if self.mac:
            return ['launchctl kickstart -k "gui/$(id -u)/com.engram.viz-server"']
        return ["systemctl --user restart engram-viz-user.service",
                "systemctl --user try-restart engram-workbench-user.service"]

    def _seat_names(self):
        cfg = self.cfg or {}
        named = [a["name"] for a in cfg.get("agents", []) if a.get("name")]
        named += [cfg.get("default") or "", self.own.lower()]
        exclude = set(cfg.get("exclude", []))
        return sorted({n for n in named if self.name_re.fullmatch(n) and n not in exclude})

    def _choose_root(self):
        """(the root the commands use, or None; a sentence when the installed one is not it)."""
        new = "/private/var/engram-snapshots" if self.mac else "/srv/engram-snapshots"
        root = self.root
        if not root:
            return new, None
        if not self.root_refusal:
            return root, None
        reason, detail = self.root_refusal
        if reason == "ancestor_writable":
            why = (f"The cause is a parent directory, not {_shown(root)} itself "
                   f"({_shown(detail)}); changing the root's own owner or mode does not fix it")
        else:
            real = os.path.realpath(root) if "symlink" in reason else root
            if _dedicated(real, self._seat_names()):
                return real, None
            why = (f"{_shown(root)} is refused ({reason}) and is not a directory made only for "
                   "this, so I print nothing that changes its owner or mode")
        if new != root and _dedicated(new, self._seat_names()):
            return new, f"{why}. The commands here use a new directory, {new}."
        return None, (f"{why}. Choose a new directory that only root can write, and run "
                      "operator-setup-viz.sh --snapshot-root with it.")

    def _root_commands(self, root):
        """Empty when the directory is not ours to change."""
        if not _dedicated(root, self._seat_names()):
            return []
        q = shlex.quote(root)
        return [f"sudo mkdir -p {q}", f"sudo chown {self.owner_group} {q}",
                f"sudo chmod 0755 {q}"]

    def _setup_command(self, script, root):
        """The setup script rewrites the service from its template, which has no --db.

        `script` is a shell word. An old system service is stopped in the same command, and
        comes back if the new one does not start."""
        option = f" --snapshot-root {shlex.quote(root)}" if root else ""
        command = f"bash {script}{option}"
        if not (self.service and self.service["system"]):
            return command
        if self.mac:
            self.you("Remove the old system-wide service by hand first: it holds the port.")
            return command
        return (f"sudo systemctl disable --now {SYSTEM_SERVICE} && {{ {command} || {{ sudo "
                f"systemctl enable --now {SYSTEM_SERVICE}; echo 'the new page did not start: the "
                "old system service is on again'; }; }")

    def _by_hand(self):
        """Repairs no command of mine makes."""
        if "list" in self.kinds:
            self.you("The service uses --no-autodetect and the config does not name its seats: "
                     "add a named seat to the config, or take --no-autodetect out of the service.")

    def single(self):
        config_repair = self.kinds & {"db", "default"}
        if config_repair and not _in_command(self.config_path):
            self.you("The config path has a control character, so I print no command for it: "
                     "take out every db key and the default by hand.")
        elif config_repair:
            writable = (os.access(self.config_path, os.W_OK)
                        and os.access(os.path.dirname(self.config_path), os.W_OK))
            say = ("Take the db keys and the default out of the viz config; a dated backup is "
                   "left beside it.")
            if writable:
                self.me(say, _repair(self.config_path))
            else:
                self.you(say, _repair(self.config_path, sudo=True))
        root, changed = self.root, False
        if "root" in self.kinds:
            root, problem = self._choose_root()
            if problem:
                self.you(problem)
            changed = bool(root) and root != self.root
            if root and _in_command(root):
                commands = self._root_commands(root)
                if commands:
                    self.you("Make the snapshot root a real directory that only root can write.",
                             *commands)
        self._by_hand()
        db_here = "unit_db" in self.kinds and not self._db_in_dropin()
        system = self.service and self.service["system"]
        script = os.path.join(_TREE, "tools", "operator-setup-viz.sh")
        usable = _in_command(script) and _in_command(root or "") and (root or not self.root)
        if (db_here or changed) and usable:
            say = ("The service passes --db, which the server refuses: rewrite the service "
                   "without it" if db_here else "Point the service at the new root")
            self.you(say + " (run this as the account that runs the page).",
                     self._setup_command(shlex.quote(script), root))
        elif system and not self.mac:
            self.you("Restart the system service, which runs the page.",
                     f"sudo systemctl restart {SYSTEM_SERVICE}")
        if not system:
            self.me("Restart the viz service (after your part, if there is one).",
                    *self._restart())

    def _db_in_dropin(self):
        """True, and said, when --db comes from a drop-in: the setup script leaves those."""
        if "unit_db" not in self.kinds or not self.service["dropin"]:
            return False
        self.you(f"A drop-in in {_shown(self.service['dropin'])} passes --db, which the server "
                 "refuses: take it out of that file by hand.")
        return True

    def _seat_owner(self, name):
        """The account to own a seat's directory, or None when I cannot tell."""
        if name == self.own.lower():
            return _name_of(os.geteuid())
        for entry in (self.cfg or {}).get("agents", []):
            if entry.get("name") == name and isinstance(entry.get("db"), str):
                return _name_of(self._db_owner(entry["db"]))
        return None

    def _db_owner(self, db):
        """The uid that owns the seat's db. When it cannot be stat'ed (a closed home), that of
        the nearest parent that can be and is not root's. Stat only: no store is opened."""
        path = _absolute(db, self.service)
        try:
            return os.stat(path).st_uid
        except (OSError, ValueError):
            pass
        while os.path.dirname(path) != path:
            path = os.path.dirname(path)
            try:
                uid = os.stat(path).st_uid
            except (OSError, ValueError):
                continue
            if uid != 0:
                return uid
        return None

    def shared(self):
        root, problem = self._choose_root()
        if problem:
            self.you(problem)
        if not root:
            return
        if not _in_command(root):
            self.you("The snapshot root path has a control character: choose another root.")
            return
        seats = self._seat_names()

        if self.service is None:
            self.you("First see which account runs the page now; this only reads.",
                     PS_COMMAND + " || true")
        # A per-user service has one account. Under a system service, or with none in sight, the
        # new per-user service is run by whoever pastes this.
        per_user = bool(self.service) and not self.service["system"] \
            and self.service["uid"] is not None
        page = _name_of(self.service["uid"]) if per_user else None
        if per_user and not page:
            self.you("I cannot name the account that runs the page: do the group and start steps "
                     "as that account, by hand.")
        commands = [f"GROUP={GROUP}",
                    f"PAGE_USER={shlex.quote(page)}" if page else 'PAGE_USER="$(id -un)"']
        if self.mac:
            commands += [
                'dseditgroup -o read "$GROUP" >/dev/null 2>&1 || sudo dseditgroup -o create '
                '"$GROUP"',
                'sudo dseditgroup -o edit -a "$PAGE_USER" -t user "$GROUP"']
        else:
            commands += ['getent group "$GROUP" >/dev/null || sudo groupadd "$GROUP"',
                         'sudo usermod -aG "$GROUP" "$PAGE_USER"']
        if per_user and not page:
            commands = [c for c in commands if "PAGE_USER" not in c]
        self.you("Choose who may read the claim text: by default a new group with only the "
                 "page's account in it, never the group all seats share (your own private group "
                 "is fine if nobody else is in it, but adding an account to it later opens every "
                 "seat's claims to that account).", *commands)

        commands, guessed = self._root_commands(root), False
        for seat in seats:
            path = shlex.quote(os.path.join(root, seat))
            owner = self._seat_owner(seat)
            make = (f"sudo mkdir -p {path} && sudo chown {shlex.quote(owner or seat)}:\"$GROUP\" "
                    f"{path} && sudo chmod 2750 {path}")
            if not owner:
                guessed = True
                make = (f"if id -u {seat} >/dev/null 2>&1; then {make}; else echo \"no account "
                        f"{seat}: make that seat's directory by hand, owned by its account\"; fi")
            commands.append(make)
        self.you("Make the root and one directory per seat, owned by that seat's account."
                 + (" Where I could not see the account I assumed it has the seat's name: check "
                    "those lines." if guessed else ""), *commands)

        if self.kinds & {"db", "default"}:
            if _in_command(self.config_path):
                self.you("Take the db keys out of the viz config, keeping each label, and keep "
                         "the default only if that seat has a directory; a dated backup is left "
                         "beside it.", _repair(self.config_path, root, sudo=True))
            else:
                self.you("The config path has a control character, so I print no command for "
                         "it: take out the db keys by hand.")
        self._by_hand()
        self._db_in_dropin()
        if not (per_user and not page):
            self._start_shared(root, page)
        self._mine_shared(root)

    def _start_shared(self, root, page):
        """One guarded command: the old service is stopped only where the new one can start."""
        tests = []
        if page:
            tests.append((f'[ "$(id -un)" != {shlex.quote(page)} ]', "echo " + shlex.quote(
                f"run this part as {page}: sign in as that account and paste the block again")))
        # An older setup script takes no arguments and would silently drop the root.
        tests.append(('! grep -q -e --snapshot-root "$SETUP" 2>/dev/null', "echo "
                      + shlex.quote("upgrade ENGRAM under this account first, then paste this "
                                    "again")))
        tests.append(("id -nG | tr ' ' '\\n' | grep -qx \"$GROUP\"",
                      self._setup_command('"$SETUP"', root)))
        lines = [f"SETUP={PAGE_SETUP}"]
        lines += [f"{'elif' if i else 'if'} {test}; then {then}"
                  for i, (test, then) in enumerate(tests)]
        lines.append("else echo 'restart the computer, then paste this block again'; fi")
        self.you("Start the page with the root, as the account that runs the page, from that "
                 "account's own ENGRAM install"
                 + (" (this also rewrites the service without --db)"
                    if "unit_db" in self.kinds and not self.service["dropin"] else "")
                 + "; if a new group was made, restart the computer first and paste the block "
                 "again (a running service manager keeps the old groups).", "\n".join(lines))

    def _mine_shared(self, root):
        own = self.own.lower()
        if not self.name_re.fullmatch(own):
            self.me("I cannot publish: this seat has no usable agent_name in its config.json.")
        else:
            seat_dir = os.path.join(root, own)
            block = json.dumps({"snapshot_publish": {
                "enabled": True, "dir": seat_dir, "reader_group": GROUP, "view": "full"}})
            self.me("After your parts for the group, the directories and the config: add this to "
                    f"{_shown(os.path.join(self.home, 'config.json'))} (my own seat only, with "
                    f"the group you chose): {block}")
            self.me("Restart this seat's owner (upgrade skill, Step 5.5 (b)); if this seat has no "
                    "running owner, say so.")
            latest = os.path.join(seat_dir, "latest.db")
            self.me("Check that latest.db is there, owned by this seat's account, in the chosen "
                    "group, mode -rw-r-----.", f"ls -l {shlex.quote(latest)}")
        self.me("After your service part: ask the page which seats show and which are still empty "
                "(an empty seat has not published yet; that is not a fault). Other seats publish "
                "for themselves.", "curl -s http://127.0.0.1:5001/api/agents")


# --- output ----------------------------------------------------------------------------------------


def paste_block(steps) -> str:
    """The "You do" block. Its sentences are no-op commands, not comments: an interactive zsh (the
    macOS default) reads a whole paste before running any of it, with comments off, so an
    apostrophe or a parenthesis in a comment breaks the paste. Quoted after `:` it does nothing."""
    lines = []
    for step in steps:
        lines.append(": " + shlex.quote(step["say"].replace("'", "\u2019")))
        lines += step["commands"]
    return "".join(line + "\n" for line in lines)


def render(result: dict) -> str:
    lines = [f"state: {result['state']}"]
    lines += [f"  - {reason}" for reason in result["reasons"]]
    lines += [f"note: {note}" for note in result["notes"]]
    if not result["i_do"]:
        lines.append("I do: nothing.")
    else:
        lines.append("I do:")
        for number, step in enumerate(result["i_do"], 1):
            lines.append(f"{number}. {step['say']}")
            lines += step["commands"]
    if not result["you_do"]:
        lines.append("You do: nothing.")
    else:
        lines.append("You do: paste this as one block.")
        lines.append("----- begin -----")
        lines.append(result["paste"].rstrip("\n"))
        lines.append("----- end -----")
    return "\n".join(lines) + "\n"


def main(argv=None) -> int:
    sys.dont_write_bytecode = True
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0], allow_abbrev=False)
    parser.add_argument("--config", help="the viz config JSON")
    parser.add_argument("--unit", help="the systemd unit or launchd plist of the viz service")
    parser.add_argument("--home", help="this seat's ENGRAM home")
    parser.add_argument("--snapshot-root", help="judge as if the service is run with this root")
    parser.add_argument("--dropins", help="read systemd drop-ins from here, not <unit>.d")
    parser.add_argument("--process-list", help="read 'user command' lines here, not from ps")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--print-unit-root", action="store_true",
                        help="only print the --snapshot-root that --unit passes, if any")
    args = parser.parse_args(argv)

    if args.print_unit_root:
        if not args.unit:
            parser.error("--print-unit-root needs --unit")
        try:
            if _stat(args.unit, "service file") is not None:
                options = read_service(args.unit, ("viz.server", "viz.workbench"))["options"]
                if options.get("--snapshot-root"):
                    print(options["--snapshot-root"])
        except Unreadable as exc:
            print(exc.why, file=sys.stderr)
            return 3
        return 0

    try:
        result = evaluate(args)
    except Exception as exc:  # a crash is "unknown", never a verdict
        result = {"state": "unknown", "reasons": [f"the check failed: {type(exc).__name__}: "
                                                  f"{_shown(exc)}"],
                  "notes": [], "i_do": [], "you_do": [{
                      "say": "Run this and send me what it prints; it only reads.",
                      "commands": [PS_COMMAND]}]}
    if result["you_do"]:
        result["paste"] = paste_block(result["you_do"])
    sys.stdout.write(json.dumps(result, indent=2) + "\n" if args.json else render(result))
    return EXIT[result["state"]]


if __name__ == "__main__":
    sys.exit(main())
