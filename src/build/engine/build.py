"""tools.engine.build — build transforms for the ENGRAM plugin tree.

Port of tools/build-plugin.sh semantics into testable Python functions.
Pure Python 3 stdlib; ZERO imports from ENGRAM runtime modules.

Each section mirrors the corresponding numbered section in build-plugin.sh.
Comments referencing bash line numbers are included where the mapping is
non-obvious.

REPLICATION NOTES (bash oddities / edge cases faithfully ported):
  - The tools/ copy loop in build-plugin.sh iterates SHIPPED_PATHS that match
    '^tools/', and for each entry, if the source is a directory it does
    ``cp -r src/. dest/`` (copy contents, not the dir itself).  Ported exactly
    using shutil.copytree(dirs_exist_ok=True).
  - templates/ uses ``cp -a`` (archive mode, preserving permissions/timestamps)
    while tools/ uses ``cp -r``.  Python's shutil.copytree does not replicate
    mtime/owner, so both are ported as copytree with the same semantics — any
    timestamp difference between legacy and engine is a nondeterminism that the
    golden test normalizes (stat skipping; only content + names are compared).
  - hooks/claude enumeration uses ``find hooks/claude -maxdepth 1 \\( -name
    '*.py' -o -name '*.sh' \\) | sort``.  Ported with os.scandir + sort.
  - agents/claude enumeration uses ``find agents/claude -maxdepth 1 -name '*.md'
    ! -name 'README.md' | sort``.  Ported identically.
  - skills/claude enumeration iterates ``skills/claude/*/`` (glob pattern).
    Ported with sorted(os.scandir()).
  - output-styles/claude iterates ``output-styles/claude/*`` files only.
  - The {{PYTHON}} substitution in start-engram-daemon.sh is replicated exactly:
    sed 's|{{PYTHON}}|$HOME/.engram/venv/bin/python3|g'
    Note: the literal '$HOME' is preserved in the file (not expanded at build
    time), matching the legacy script comment and behavior.
  - The same {{PYTHON}} substitution also applies to hooks.json's "command"
    strings (added #hooks-bare-python3-crash) — every hook now invokes the
    pinned venv python instead of bare `python3`, which on some hosts (e.g.
    a stock macOS install, where /usr/bin/python3 is Apple's CLT-bundled
    3.9.6) is too old for hooks using PEP 604 union-type annotations.
  - hooks.json is filtered BEFORE hook scripts are copied (same ordering as
    build-plugin.sh step 3).
  - The hooks.json filter uses PLUGIN_ROOT variable to write the filtered result
    — same output path and indent/newline-trailing behavior as the embedded
    Python in build-plugin.sh.
  - The consistency gate (step 6b) is all-or-nothing: every reference in the
    built hooks.json must exist on disk.
  - plugin.json is copied from repo_root/plugin.json.
  - .mcp.json is written from src/build/packaging/mcp.json (NOT repo-root .mcp.json) and
    renamed to .mcp.json at the plugin root.
  - Build manifest paths list is ordered by the copy sequence (not alphabetical),
    matching COPIED_PATHS accumulation order in the bash script.

FLAG: The bash script's COPIED_PATHS list records "packaging/mcp.json" as the
path for the .mcp.json source — this is an artifact of how the bash script
tracks source paths, not destination paths.  We replicate this in
shipped_paths of the build manifest.

Amendment 4 addition (engram-alpha#2537, part of #1991)
---------------------------------------------------------
The former root-files / tools/ / templates/ sections (three near-identical
copies of the same src/dst-resolution logic, each claiming one hardcoded
path prefix with no catch-all) are replaced by ONE generic loop over
``_copy_manifest_entry()`` — see that function's own docstring. Confirmed
by a real build (not just by reading the old filters) that the prefix
approach silently dropped any manifest entry under an unclaimed folder;
the fix is that the generic loop has no prefix list to fall through at
all. hooks/skills/agents/output-styles keep their own copy sections below
(they carry real per-section processing — hooks.json filtering/
substitution, the codex .md->.toml conversion — that stays code, not
data) but their flatten targets (``*/claude/*`` -> ``*/*``) are now read
from each entry's own ``dest`` field rather than hardcoded inline, via the
same ``_copy_manifest_entry`` primitive / the same field the generic loop
reads.

Phase 3 additions
-----------------
  - Platform profiles (src/build/packaging/platforms/): loaded at build time and baked
    into the bundle root as ``platform.json`` (read-only runtime fact).
  - --target claude-code|codex|antigravity (default: claude-code = today's
    behavior).  Each target has its own arm in TARGET_EMITTERS; an unknown one
    is refused.
    For antigravity: emits .antigravity-plugin/plugin.json, mcp_config.json and
    a root hooks.json that wires the model record hook (manifest entries with a
    "targets" list ship only there); the profile's "exclude" list drops agents,
    output styles and
    hooks/hooks.json, and its "unavailable_names" table (names the
    harness's documentation does not list as its own) puts a note on
    skills.
    For codex: emits .codex-plugin/plugin.json, hooks.json references
    the profile's plugin_root_env (CLAUDE_PLUGIN_ROOT — Codex injects this
    variable natively), and the MCP config is emitted as a plain JSON object.
  - --identity self|foreign (default: self = today's behavior).
    foreign drops identity_coupled entries from tiers.json regardless of tier,
    then runs a leak-scan VALIDATE step over the emitted tree.
  - --engram-home <path>: parameterizes ENGRAM_HOME pinning in hook commands
    for foreign bundles (substituted during hooks.json generation).
"""

from __future__ import annotations

import json
import os
import re
import shlex
import shutil
import subprocess
import unicodedata
from datetime import datetime, timezone
from typing import Any, NoReturn

from .manifest import select_shippables, load_manifest, resolve_tier
from .home_path_class import disallowed_home_path_regex


# ---------------------------------------------------------------------------
# constants
# ---------------------------------------------------------------------------

HOOK_REF_RE = re.compile(r'\bhooks/([A-Za-z0-9_\-]+\.(?:py|sh))\b')

PYTHON_SUBSTITUTION_TARGET = "{{PYTHON}}"
PYTHON_SUBSTITUTION_VALUE = "$HOME/.engram/venv/bin/python3"

# The four manifest-path prefixes with their OWN copy section below (hooks.json
# filtering + substitution, the skills/agents/output-styles tree copies, the
# codex .md->.toml agent conversion) — every OTHER shipped entry goes through
# the generic manifest-driven loop (engram-alpha#2537 amendment 4). Declared
# once, here, so the generic loop's exclusion and the special sections' own
# entry lookups can't drift apart into two different definitions of "special."
SPECIAL_COPY_PREFIXES = (
    "hooks/claude/",
    "skills/claude/",
    "agents/claude/",
    "output-styles/claude/",
)

# Patterns that must not appear in a foreign bundle: the absolute-home-path
# class (default-deny), defined once in home_path_class.py and shared with
# scan-leaks.py.  Any /home/<name>/ or /Users/<name>/ whose <name> is not in the
# declared allowed set is a leak, so no seat is protected by name only.  The
# deployment default under the shared coordination folder is in that allowed set
# (a configurable environment-variable default, not a personal identity).
# Bare names (a seat name with no path around it) are deliberately NOT scanned
# here: that is the name-leak gate's domain, which scans with a roster in CI.
FOREIGN_LEAK_PATTERNS: list[re.Pattern[str]] = [
    disallowed_home_path_regex(),
]

SCAN_EXTENSIONS = {".py", ".md", ".sh", ".json", ".template", ".service"}
SKIP_DIRS = {".git", "__pycache__", "node_modules"}
# scan-leaks.py self-matches on its own pattern literals; skip it in the scanner
SKIP_FILES = {"scan-leaks.py"}


# ---------------------------------------------------------------------------
# build-time version stamping
# ---------------------------------------------------------------------------


SOURCE_DATE_EPOCH_VAR = "SOURCE_DATE_EPOCH"

_EPOCH_RE = re.compile(r"-?[0-9]+", re.ASCII)


def resolve_build_stamp() -> tuple[str, str]:
    """Return ``(stamp, source)`` for this build.

    ``source`` is ``"SOURCE_DATE_EPOCH"`` when that variable is set, else
    ``"clock"``.  A set-but-bad value REFUSES (``_die``) and never falls back
    to the clock; see :func:`compute_build_version` for why.
    """
    raw = os.environ.get(SOURCE_DATE_EPOCH_VAR)
    if raw is None:
        return datetime.now(tz=timezone.utc).strftime("%Y%m%d%H%M%S"), "clock"

    # A value past a few dozen characters is clipped in the message only.
    shown = repr(raw) if len(raw) <= 64 else f"{raw[:32]!r}... ({len(raw)} characters)"

    def _refuse(why: str) -> NoReturn:
        _die(
            f"{SOURCE_DATE_EPOCH_VAR}={shown} {why}. It must be a base-10 integer "
            f"count of Unix seconds, not before 1970 (refusing rather than "
            f"falling back to the clock, which would make this build look "
            f"reproducible when it is not)"
        )

    text = raw.strip()
    # int() would also take "+5", "1_000" and non-ASCII digits; none of those
    # is a plain count of seconds, so the shape is checked first.
    if not _EPOCH_RE.fullmatch(text):
        _refuse("is not a base-10 integer")
    # int() sits inside the try: past Python's int-string digit limit (4300)
    # it raises ValueError itself, and that must be the same named refusal.
    try:
        ts = int(text)
        if ts < 0:
            _refuse("is negative")
        stamp = datetime.fromtimestamp(ts, tz=timezone.utc).strftime("%Y%m%d%H%M%S")
    except (OverflowError, OSError, ValueError):
        _refuse("is out of range")
    return stamp, SOURCE_DATE_EPOCH_VAR


def compute_build_version(repo_root: str, base_version: str, stamp: str | None = None) -> str:
    """Compute a unique per-rebuild plugin version string.

    Format: ``<base_version>-dev.<YYYYMMDDHHMMss>.<sha7>``

    The prerelease form (``-dev.``) is used rather than semver build metadata
    (``+``) because the Claude Code plugin manager's comparison semantics for
    build metadata are not exposed in this repo.  The prerelease form orders
    correctly under semver and is universally accepted by JSON schema validators.

    The timestamp leads the prerelease identifier chain (rather than the sha)
    because semver prerelease identifiers compare left-to-right.  With the sha
    first, a rebuild at a lexically-lower sha could compare as a downgrade under
    precedence-based comparators even though the timestamp is strictly later.
    Timestamp-first is strictly monotonic under precedence comparators AND still
    unique under difference comparators — robust under unknown plugin-manager
    semantics.

    Within a single build invocation this function should be called ONCE and the
    result threaded through to every place that emits a version string — callers
    must not call it multiple times, as the timestamp component moves between calls.

    Reproducible builds (#5061): when the environment variable
    ``SOURCE_DATE_EPOCH`` is set, it must be a base-10 integer count of Unix
    seconds (outer whitespace is stripped; ``+``, ``_``, inner whitespace and
    non-ASCII digits are refused), and the stamp is that instant in UTC instead
    of the clock.  Two builds of one commit with the same value then carry the
    same version string, which is what lets a release key holder sign a digest
    of the built plugin root into a tag (the #4327 self-reload gate).  Releases
    should set it to the tagged commit's committer time
    (``git log -1 --format=%ct <commit>``); no release step sets it yet
    (#5061).  A set value that is empty,
    unparseable, negative or out of range for ``datetime.fromtimestamp`` makes
    the build REFUSE (``RuntimeError`` through ``_die``, naming the variable and
    the value) and never falls back to the clock: a silent fallback would make a
    release build look reproducible while it is not.  Unset, the clock is used
    as before.

    ``stamp`` lets a caller that already resolved the stamp (via
    :func:`resolve_build_stamp`, to also record its source in the build
    manifest) pass it in so the clock is read once.

    The sha7 reflects committed HEAD, not working-tree state; uncommitted changes
    do not alter the sha component — the timestamp provides per-rebuild uniqueness.

    Parameters
    ----------
    repo_root:
        Absolute path to the engram-alpha repo root.  Used for ``git rev-parse``.
    base_version:
        The SSoT base version to stamp onto (e.g. ``plugin.json``'s ``"version"``
        field, read by the caller).  The caller is responsible for reading the
        current SSoT value and a sensible fallback (e.g. ``"0.1.0"``) if
        ``plugin.json`` is missing or malformed — this function does not read
        ``plugin.json`` itself and does not hardcode a base version.

    Returns
    -------
    str
        Version string, e.g. ``"0.1.0-dev.20260606153042.1a4c9b4"`` for
        ``base_version="0.1.0"``.  Falls back to
        ``"<base_version>-dev.<stamp>.unknown"`` if git is unavailable.
    """
    # Short SHA of HEAD at the source tree
    try:
        sha7 = subprocess.check_output(
            ["git", "rev-parse", "--short", "HEAD"],
            cwd=repo_root,
            stderr=subprocess.DEVNULL,
            text=True,
        ).strip() or "unknown"
    except (subprocess.CalledProcessError, FileNotFoundError, OSError):
        sha7 = "unknown"

    # Semver §9: numeric identifiers MUST NOT include leading zeroes.
    # A pure-numeric sha7 (e.g. "0149257") would violate this; prefix with "g"
    # (git-describe convention) to make it alphanumeric, which has no such
    # restriction.
    if sha7.isdigit():
        sha7 = "g" + sha7

    # UTC timestamp — second-level granularity so consecutive dirty-tree
    # rebuilds at the same SHA produce distinct version strings
    if stamp is None:
        stamp, _source = resolve_build_stamp()

    # Timestamp leads the prerelease chain: semver identifiers compare
    # left-to-right, so timestamp-first is strictly monotonic under
    # precedence-based comparators regardless of sha lexical ordering.
    # The sha remains as the second identifier for per-commit uniqueness.
    # (The 14-digit timestamp begins with '2', so no leading-zero issue there;
    # the isdigit guard above still applies to sha7, now the second identifier.)
    return f"{base_version}-dev.{stamp}.{sha7}"


# ---------------------------------------------------------------------------
# platform profile helpers
# ---------------------------------------------------------------------------


def load_platform_profile(repo_root: str, target: str) -> dict[str, Any]:
    """Load and return a platform profile from packaging/platforms/<target>.json.

    Parameters
    ----------
    repo_root:
        Absolute path to the engram-alpha repo root.
    target:
        Platform target name (e.g. "claude-code", "codex").

    Returns
    -------
    dict
        The parsed platform profile.

    Raises
    ------
    FileNotFoundError
        If the profile file does not exist.
    ValueError
        If the profile is missing a required "platform" field.
    """
    profile_path = os.path.join(repo_root, "src", "build", "packaging", "platforms", f"{target}.json")
    if not os.path.isfile(profile_path):
        raise FileNotFoundError(
            f"Platform profile not found: {profile_path} "
            f"(target={target!r})"
        )
    with open(profile_path, encoding="utf-8") as f:
        profile = json.load(f)
    if "platform" not in profile:
        raise ValueError(
            f"Platform profile {profile_path} is missing required 'platform' field"
        )
    return profile


def bake_platform_json(plugin_root: str, profile: dict[str, Any]) -> None:
    """Write the platform profile as platform.json at the bundle root.

    Parameters
    ----------
    plugin_root:
        Absolute path to the output plugin directory.
    profile:
        The platform profile dict (from load_platform_profile).
    """
    dest = os.path.join(plugin_root, "platform.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(profile, f, indent=2)
        f.write("\n")


# ---------------------------------------------------------------------------
# profile exclude list
# ---------------------------------------------------------------------------


# The one build-generated file an exclude entry can name; it is not a manifest
# mechanism, so the generation step asks for it by this path.
HOOKS_JSON_PATH = "hooks/hooks.json"


def _is_excluded(path: str, exclude: list[str]) -> bool:
    """True if a bundle path falls under an exclude entry.

    An entry ending in "/" is a directory prefix; any other entry names one
    path (or that directory's contents), so a cut-off name matches nothing.
    """
    return any(
        path.startswith(e) if e.endswith("/") else path == e or path.startswith(e + "/")
        for e in exclude
    )


def apply_exclude(
    manifest: dict[str, Any],
    entries: list[dict[str, Any]],
    exclude: list[str],
) -> tuple[list[dict[str, Any]], set[str]]:
    """Drop excluded entries; return ``(kept, excluded manifest paths)``.

    An entry is matched on its manifest path and on its bundle destination.
    Every exclude entry must match something in the whole manifest (any tier)
    or HOOKS_JSON_PATH, so a typo cannot silently ship what it meant to drop.
    """
    def paths(entry: dict[str, Any]) -> tuple[str, str]:
        return entry["path"], entry.get("dest", entry["path"])

    known = {p for entry in manifest.get("mechanisms", []) for p in paths(entry)}
    known.add(HOOKS_JSON_PATH)
    for item in exclude:
        if not any(_is_excluded(p, [item]) for p in known):
            _die(f"Platform profile exclude entry {item!r} matches nothing")

    kept: list[dict[str, Any]] = []
    dropped: set[str] = set()
    for entry in entries:
        if any(_is_excluded(p, exclude) for p in paths(entry)):
            dropped.add(entry["path"])
        else:
            kept.append(entry)
    return kept, dropped


# ---------------------------------------------------------------------------
# manifest "targets": an entry that ships in some targets only
# ---------------------------------------------------------------------------


def apply_targets(
    manifest: dict[str, Any],
    entries: list[dict[str, Any]],
    target: str,
) -> list[dict[str, Any]]:
    """Drop the entries whose ``targets`` list does not name ``target``.

    No ``targets`` field means every target.  Every declared value in the whole
    manifest (any tier) is checked, so a misspelt name is an error and cannot
    silently drop a file.
    """
    for entry in manifest.get("mechanisms", []):
        if "targets" not in entry:
            continue
        names = entry["targets"]
        if (
            not isinstance(names, list)
            or not names
            or any(n not in TARGET_EMITTERS for n in names)
        ):
            _die(
                f"Manifest entry {entry['path']!r} has a bad targets value {names!r}: "
                f"it must be a non-empty list of {', '.join(sorted(TARGET_EMITTERS))}"
            )
    return [e for e in entries if target in e.get("targets", [target])]


# ---------------------------------------------------------------------------
# skill notes for names a harness's documentation does not list as its own
# ---------------------------------------------------------------------------


def find_unavailable_names(text: str, table: list[Any]) -> list[str]:
    """Return the names from ``table`` that ``text`` uses, in table order.

    A table item is a name, or ``{"name": ..., "tool_only": true}`` for a name
    that is also an ordinary word: that one counts only in backticks, or
    followed by "(" or "tool".
    """
    found: list[str] = []
    for item in table:
        tool_only = isinstance(item, dict) and bool(item.get("tool_only"))
        name = item["name"] if isinstance(item, dict) else item
        word = re.escape(name)
        if tool_only:
            pattern = rf"`{word}[`(]|(?<![\w.]){word}(?:\(|[ -]tool\b)"
        elif name.startswith("/"):
            # a slash command, not a piece of a file path
            pattern = rf"(?<![\w./~-]){word}(?![\w/-]|\.\w)"
        else:
            head = r"(?<!\w)" if re.match(r"\w", name[0]) else ""
            tail = r"(?!\w)" if re.match(r"\w", name[-1]) else ""
            pattern = head + word + tail
        if re.search(pattern, text):
            found.append(name)
    return found


def add_skill_notes(skills_root: str, table: list[Any]) -> int:
    """Put one note line after the frontmatter of each SKILL.md that matches.

    Returns the number of skills noted.
    """
    noted = 0
    for skill_name in sorted(os.listdir(skills_root)):
        path = os.path.join(skills_root, skill_name, "SKILL.md")
        if not os.path.isfile(path):
            continue
        with open(path, encoding="utf-8", newline="") as f:
            text = f.read()
        names = find_unavailable_names(text, table)
        if not names:
            continue
        frontmatter = re.match(r"---\n.*?\n---\n", text, re.S)
        if frontmatter is None:
            _die(f"skills/{skill_name}/SKILL.md has no frontmatter to put a note after")
        end = frontmatter.end()
        note = (
            "> Written for Claude Code. This harness's documentation does not list "
            "these names as its own: "
            f"{', '.join(names)}.\n"
        )
        with open(path, "w", encoding="utf-8", newline="") as f:
            f.write(text[:end] + note + text[end:])
        noted += 1
    return noted


# ---------------------------------------------------------------------------
# identity-axis helpers
# ---------------------------------------------------------------------------


def select_shippables_with_identity(
    manifest: dict[str, Any],
    tier: str,
    identity: str,
    target: str = "claude-code",
) -> list[dict[str, Any]]:
    """Return shippable entries, filtering identity_coupled when identity=foreign
    and entries whose ``targets`` list does not name ``target``.

    Extends select_shippables with the identity axis:
      - identity=self (default): no additional filtering (today's behavior).
      - identity=foreign: drops any entry with identity_coupled=true, regardless
        of tier.

    Parameters
    ----------
    manifest:
        Parsed tiers.json dict.
    tier:
        Passed through to select_shippables.
    identity:
        "self" or "foreign".
    target:
        The platform target (see :func:`apply_targets`).

    Returns
    -------
    list[dict]
        Filtered shippable entries.
    """
    entries = apply_targets(manifest, select_shippables(manifest, tier), target)
    if identity == "foreign":
        entries = [e for e in entries if not e.get("identity_coupled")]
    return entries


# ---------------------------------------------------------------------------
# codex-specific emission helpers
# ---------------------------------------------------------------------------


def emit_codex_plugin_json(
    plugin_root: str,
    repo_root: str,
    profile: dict[str, Any],
    build_version: str | None = None,
    plugin_data: dict | None = None,
) -> None:
    """Emit .codex-plugin/plugin.json at the bundle root.

    Mirrors the shape from the verified test bundle:
      { name, version, description }
    Derives name/description from the repo's plugin.json; uses build_version
    for the version field (stamped at build time) when provided.

    Parameters
    ----------
    plugin_root:
        Absolute path to the output plugin directory.
    repo_root:
        Absolute path to the repo root (source of plugin.json).
    profile:
        The loaded codex platform profile (unused here beyond validation).
    build_version:
        Pre-computed build version string (from compute_build_version).
        When provided, this overrides the version in the source plugin.json.
        When None, falls back to the source plugin.json version.
    plugin_data:
        Pre-loaded plugin.json dict (already resolved via source_root in the
        caller). When provided, the file read is skipped — avoids a redundant
        open and ensures source_root is honoured correctly.
    """
    if plugin_data is not None:
        src_data = plugin_data
    else:
        src_plugin = os.path.join(repo_root, "plugin.json")
        with open(src_plugin, encoding="utf-8") as f:
            src_data = json.load(f)

    codex_plugin_dir = os.path.join(plugin_root, ".codex-plugin")
    os.makedirs(codex_plugin_dir, exist_ok=True)

    version = build_version if build_version is not None else src_data.get("version", "0.1.0")

    codex_manifest = {
        "name": src_data.get("name", "engram"),
        "version": version,
        "description": src_data.get("description", ""),
        "paths": {
            "skills": "skills/",
            "mcp_servers": ".mcp.json",
            "hooks": "hooks/hooks.json",
        },
    }
    dest = os.path.join(codex_plugin_dir, "plugin.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(codex_manifest, f, indent=2)
        f.write("\n")


def emit_codex_mcp_json(
    plugin_root: str,
    repo_root: str,
    profile: dict[str, Any],
    engram_home: str | None,
) -> None:
    """Emit .mcp.json for codex.

    Codex natively injects CLAUDE_PLUGIN_ROOT and CLAUDE_PLUGIN_DATA into hook
    subprocess environments — it keeps the Claude-compatible variable names for
    plugin-ecosystem compatibility (same hooks.json schema, same stdin-JSON
    protocol, same event names as Claude Code).  Hook commands therefore use
    ${CLAUDE_PLUGIN_ROOT} and resolve correctly without any renaming.

    NOTE: whether Codex also expands ${CLAUDE_PLUGIN_ROOT} inside .mcp.json
    *command* strings at load time is empirically UNVERIFIED — the working E2E
    test bundle hardcoded an absolute MCP path.  MCP absolute-path handling is a
    deliberate follow-up, not fixed here.

    The ENGRAM_HOME env is set in the mcp server env dict if engram_home is
    provided.

    Parameters
    ----------
    plugin_root:
        Absolute path to the output plugin directory.
    repo_root:
        Absolute path to the repo root.
    profile:
        The loaded codex platform profile.
    engram_home:
        Optional ENGRAM_HOME path to pin in the MCP config env.
    """
    root_env = profile.get("plugin_root_env", "CLAUDE_PLUGIN_ROOT")
    server_entry: dict[str, Any] = {
        "command": f"${{{root_env}}}/launch-engram-server.sh",
        "args": [],
    }
    if engram_home is not None:
        server_entry["env"] = {"ENGRAM_HOME": engram_home}

    mcp_config = {"mcpServers": {"engram": server_entry}}

    dest = os.path.join(plugin_root, ".mcp.json")
    with open(dest, "w", encoding="utf-8") as f:
        json.dump(mcp_config, f, indent=2)
        f.write("\n")


def rewrite_hooks_for_codex(
    hooks_cfg: dict[str, Any],
    profile: dict[str, Any],
    engram_home: str | None,
) -> dict[str, Any]:
    """Rewrite hook commands to use the codex profile's plugin_root_env.

    Replaces ${CLAUDE_PLUGIN_ROOT} with ${<plugin_root_env>} in all hook
    commands.  If engram_home is given, a command that has no ENGRAM_HOME= of
    its own gets ENGRAM_HOME=<path> in front, with the path quoted for ``sh``.

    With codex.json correctly setting plugin_root_env = "CLAUDE_PLUGIN_ROOT",
    this function becomes a no-op for the variable substitution (replacing
    ${CLAUDE_PLUGIN_ROOT} with ${CLAUDE_PLUGIN_ROOT}), which is the correct
    behavior: Codex injects CLAUDE_PLUGIN_ROOT into hook subprocess envs.

    Parameters
    ----------
    hooks_cfg:
        Filtered hooks.json dict (already tier/identity filtered).
    profile:
        The loaded codex platform profile.
    engram_home:
        Optional ENGRAM_HOME path to prepend to hook commands.

    Returns
    -------
    dict
        Rewritten hooks config.
    """
    root_env = profile.get("plugin_root_env", "CLAUDE_PLUGIN_ROOT")
    old_root = "${CLAUDE_PLUGIN_ROOT}"
    new_root = f"${{{root_env}}}"

    def _rewrite_cmd(cmd: str) -> str:
        # Replace plugin root env reference
        cmd = cmd.replace(old_root, new_root)
        # Prepend ENGRAM_HOME if requested and not already present
        if engram_home is not None and "ENGRAM_HOME=" not in cmd:
            cmd = f"ENGRAM_HOME={shlex.quote(engram_home)} {cmd}"
        return cmd

    import copy
    result = copy.deepcopy(hooks_cfg)
    for event_name, groups in result.get("hooks", {}).items():
        for group in groups:
            for entry in group.get("hooks", []):
                if "command" in entry:
                    entry["command"] = _rewrite_cmd(entry["command"])
    return result




# ---------------------------------------------------------------------------
# Codex custom-agent transform helpers
# ---------------------------------------------------------------------------


def _parse_agent_frontmatter(src_path: str) -> tuple[dict[str, Any], str]:
    """Parse the small YAML-frontmatter subset used by agents/claude/*.md.

    The build engine intentionally stays stdlib-only, so this is not a general
    YAML parser. It handles the scalar and one-line list shapes present in the
    shipped fairy specs: ``key: value``, ``tools: *``, and
    ``tools: [Read, Write]``.
    """
    with open(src_path, encoding="utf-8") as f:
        text = f.read()
    if not text.startswith("---\n"):
        raise ValueError(f"Agent spec missing YAML frontmatter: {src_path}")

    try:
        _blank, frontmatter, body = text.split("---\n", 2)
    except ValueError as exc:
        raise ValueError(f"Agent spec has unterminated frontmatter: {src_path}") from exc

    data: dict[str, Any] = {}
    for raw_line in frontmatter.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        if ":" not in line:
            raise ValueError(f"Unsupported frontmatter line in {src_path}: {raw_line!r}")
        key, value = line.split(":", 1)
        key = key.strip()
        value = value.strip()
        if value.startswith("[") and value.endswith("]"):
            inner = value[1:-1].strip()
            data[key] = [item.strip() for item in inner.split(",") if item.strip()]
        elif value.lower() in {"true", "false"}:
            data[key] = value.lower() == "true"
        else:
            data[key] = value
    return data, body.lstrip("\n")


def _agent_tools_to_list(raw_tools: Any) -> list[str] | str:
    if raw_tools == "*":
        return "*"
    if isinstance(raw_tools, list):
        return [str(t).strip() for t in raw_tools if str(t).strip()]
    if isinstance(raw_tools, str):
        return [t.strip() for t in raw_tools.split(",") if t.strip()]
    return []


def _codex_model_config(profile: dict[str, Any], claude_tier: str | None) -> dict[str, str]:
    """Map an explicit Claude-style model tier through ``codex.json``.

    An omitted model is semantically meaningful on both platforms: Codex
    resolves the custom agent through its normal precedence rules (including
    configured ``[agents]`` defaults before parent fallback).  Keep
    ``default_agent_model_tier`` as the backward-compatible fallback for an
    explicit tier unknown to an older/newer profile, but never use it to fill
    an omitted canonical field.
    """
    if not claude_tier:
        return {}
    tiers = profile.get("agent_model_tiers", {})
    default_tier = profile.get("default_agent_model_tier", "sonnet")
    cfg = tiers.get(claude_tier) or tiers.get(default_tier) or {}
    return {k: str(v) for k, v in cfg.items() if v is not None}


def _toml_scalar(value: Any) -> str:
    """Return a TOML-safe scalar using JSON string escaping for strings."""
    if isinstance(value, bool):
        return "true" if value else "false"
    return json.dumps(str(value), ensure_ascii=False)


def _toml_array(values: list[str]) -> str:
    """Return a TOML-safe string array."""
    return "[" + ", ".join(_toml_scalar(value) for value in values) + "]"


def _engram_mcp_tool_names(tools: list[str] | str) -> list[str]:
    """Extract raw ENGRAM MCP tool names from Claude-style tool identifiers.

    Claude agent specs name MCP tools as ``mcp__engram__engram_query`` (direct
    install) or ``mcp__plugin_engram_engram__engram_query`` (plugin install).
    Codex MCP policy allowlists use the server-local tool name (``engram_query``)
    under the installed plugin MCP policy table. Both prefixes strip to the same
    local name; deduplicate so a spec listing both forms emits each name once.
    """
    if tools == "*":
        return []
    _PREFIXES = ("mcp__engram__", "mcp__plugin_engram_engram__")
    seen: set[str] = set()
    result: list[str] = []
    for tool in tools:
        if not isinstance(tool, str):
            continue
        for prefix in _PREFIXES:
            if tool.startswith(prefix):
                name = tool[len(prefix):]
                if name not in seen:
                    seen.add(name)
                    result.append(name)
                break
    return result


def _emit_codex_agent_toml(
    src_path: str,
    dest_path: str,
    manifest_key: str,
    profile: dict[str, Any],
) -> None:
    """Transform a Claude Markdown fairy spec into Codex custom-agent TOML."""
    meta, body = _parse_agent_frontmatter(src_path)

    name = meta.get("name")
    description = meta.get("description")
    if not name or not description:
        raise ValueError(f"Agent spec {src_path} missing required name/description")

    tools = _agent_tools_to_list(meta.get("tools", []))
    model_cfg = _codex_model_config(profile, meta.get("model"))

    notes: list[str] = [
        "# Codex transform metadata",
        f"- Source Claude spec: `{manifest_key}`.",
    ]
    if "isolation" in meta:
        notes.append(
            f"- Claude isolation: `{meta['isolation']}`. Preserve this operationally; "
            "keep the task scoped and isolated from unrelated work."
        )
    if meta.get("default_background") is True:
        notes.append(
            "- Claude default_background: true. You may work without chatty progress "
            "updates; return a concise structured handoff when done."
        )
    if tools == "*":
        notes.append("- Claude tools whitelist: `*` (full tool access in the source spec).")
    elif tools:
        notes.append("- Claude tools whitelist: " + ", ".join(f"`{tool}`" for tool in tools) + ".")
    notes.append(
        "- Codex custom-agent TOML cannot express every Claude frontmatter field; "
        "the non-equivalent fields above are preserved here as instructions."
    )

    developer_instructions = "\n".join(notes) + "\n\n" + body

    lines: list[str] = [
        f"name = {_toml_scalar(name)}",
        f"description = {_toml_scalar(description)}",
        f"developer_instructions = {_toml_scalar(developer_instructions)}",
    ]
    for key in ("model", "model_reasoning_effort"):
        if key in model_cfg:
            lines.append(f"{key} = {_toml_scalar(model_cfg[key])}")

    # Codex custom-agent config inherits optional config fields when omitted.
    # For fairies whose Claude whitelist has no ENGRAM MCP entry, explicitly
    # clear MCP servers so a parent session's ENGRAM write tools do not leak in.
    # For fairies with explicit ENGRAM MCP entries, preserve the whitelist as
    # a Codex MCP allowlist instead of inheriting the whole server.  This keeps
    # read-only dream/summary fairies read-only while the dream-master's
    # enumerated list carries its write tools (engram-alpha#4323; it was
    # ``tools: *`` before). Other MCP servers are NOT cleared here.
    engram_tools = _engram_mcp_tool_names(tools)
    if tools != "*" and not engram_tools:
        lines.append("mcp_servers = {}")
    elif engram_tools:
        # ENGRAM is provided by the installed plugin, not by a top-level
        # user-defined MCP server.  In Codex config, plugin-bundled MCP tool
        # policy lives under [plugins."<plugin>@<marketplace>".mcp_servers.*].
        # Emitting a partial [mcp_servers.engram] table with only enabled_tools
        # is malformed because top-level MCP server tables require a transport
        # (command or url).
        plugin_policy_id = profile.get("plugin_mcp_policy_id", "engram@engram-local")
        lines.extend(
            [
                "",
                f"[plugins.{_toml_scalar(plugin_policy_id)}.mcp_servers.engram]",
                f"enabled_tools = {_toml_array(engram_tools)}",
            ]
        )

    with open(dest_path, "w", encoding="utf-8") as f:
        f.write("\n".join(lines))
        f.write("\n")


# ---------------------------------------------------------------------------
# antigravity-specific emission helpers
# ---------------------------------------------------------------------------


ANTIGRAVITY_SCHEMA = "https://antigravity.google/schemas/v1/plugin.json"

ANTIGRAVITY_RECORD_HOOK = "engram-agy-model-record.py"
ANTIGRAVITY_CONTEXT_HOOK = "engram-agy-context.py"


def antigravity_hook_command(script: str, engram_home: str | None, *args: str) -> str:
    """One Antigravity hook's command.

    The vendor runs a hook command through ``sh`` from the plugin root, so the
    script path is relative.  ``-B`` because the plugin folder is read-only.
    The vendor promises ``env`` to MCP servers only, so a custom home is put in
    the command too, or a hook would use another home than the one the server
    writes to.  ``args`` are fixed words of this build, not quoted.
    """
    command = " ".join([f'"{PYTHON_SUBSTITUTION_VALUE}" -B ./hooks/{script}', *args])
    if engram_home is not None:
        command = f"ENGRAM_HOME={shlex.quote(engram_home)} {command}"
    return command


def _antigravity_context_hooks(engram_home: str | None) -> dict[str, Any]:
    """The two context events.  Their handlers sit directly under the event key:
    the vendor ignores a matcher there.  Each timeout is above the adapter's own
    deadline for the event."""
    return {
        event: [
            {
                "type": "command",
                "command": antigravity_hook_command(ANTIGRAVITY_CONTEXT_HOOK, engram_home, event),
                "timeout": timeout,
            }
        ]
        for event, timeout in (("SessionStart", 55), ("PreInvocation", 20))
    }


def check_pinned_home(engram_home: str | None) -> None:
    """Refuse a ``--engram-home`` that a hook could not use at run time.

    The path is used as it is given: ``~`` and ``$NAME`` are not expanded.
    """
    if engram_home is None:
        return
    if (
        not engram_home
        or not os.path.isabs(engram_home)
        # Cs: a byte that is not UTF-8 arrives as a lone surrogate.
        or any(unicodedata.category(c) in ("Cc", "Cs") for c in engram_home)
    ):
        _die(
            f"--engram-home {engram_home!r} is refused for this target: it must be "
            f"a non-empty absolute path in valid UTF-8, without control characters"
        )


def _command_strings(node: Any):
    """Every string under a ``command`` key, at any depth."""
    if isinstance(node, dict):
        for key, value in node.items():
            if key == "command" and isinstance(value, str):
                yield value
            else:
                yield from _command_strings(value)
    elif isinstance(node, list):
        for value in node:
            yield from _command_strings(value)


def check_native_hooks(plugin_root: str, hooks_rel: str) -> list[str]:
    """The hooks.json gate for the vendor's native shape.

    Returns the sorted ``hooks/<file>`` names that a command refers to and the
    bundle does not hold.  A file that names no hook script at all is refused:
    a gate that finds nothing to check must not pass.
    """
    with open(os.path.join(plugin_root, hooks_rel), encoding="utf-8") as f:
        data = json.load(f)
    referenced = {
        m.group(1)
        for command in _command_strings(data)
        for m in HOOK_REF_RE.finditer(command)
    }
    if not referenced:
        _die(f"{hooks_rel} consistency check failed: it names no hook script")
    return sorted(
        name for name in referenced
        if not os.path.exists(os.path.join(plugin_root, "hooks", name))
    )


def _write_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")


# ---------------------------------------------------------------------------
# per-target manifest arms
# ---------------------------------------------------------------------------
#
# Each arm writes its target's manifest and MCP config and returns the paths to
# record as copied.  build_plugin() refuses a target that has no arm here.


def _emit_claude_code_target(
    plugin_root: str,
    repo_root: str,
    profile: dict[str, Any],
    plugin_data: dict[str, Any],
    engram_home: str | None,
) -> list[str]:
    # Source: src/build/packaging/mcp.json → destination: .mcp.json at plugin root
    shutil.copy2(
        os.path.join(repo_root, "src", "build", "packaging", "mcp.json"),
        os.path.join(plugin_root, ".mcp.json"),
    )
    return ["packaging/mcp.json"]


def _emit_codex_target(
    plugin_root: str,
    repo_root: str,
    profile: dict[str, Any],
    plugin_data: dict[str, Any],
    engram_home: str | None,
) -> list[str]:
    # Codex: emit .codex-plugin/plugin.json instead of a raw .mcp.json copy
    _log("  (codex) emitting .codex-plugin/plugin.json")
    emit_codex_plugin_json(
        plugin_root, repo_root, profile,
        build_version=plugin_data["version"], plugin_data=plugin_data,
    )
    _log("  (codex) emitting .mcp.json (no ${CLAUDE_PLUGIN_ROOT})")
    emit_codex_mcp_json(plugin_root, repo_root, profile, engram_home)
    return [".codex-plugin/plugin.json", ".mcp.json"]


def _emit_antigravity_target(
    plugin_root: str,
    repo_root: str,
    profile: dict[str, Any],
    plugin_data: dict[str, Any],
    engram_home: str | None,
) -> list[str]:
    manifest_rel = profile["plugin_manifest"]
    mcp_rel = profile["mcp_config"]

    # The vendor schema allows no extra keys.
    _log(f"  (antigravity) emitting {manifest_rel}")
    _write_json(
        os.path.join(plugin_root, manifest_rel),
        {
            "$schema": ANTIGRAVITY_SCHEMA,
            "name": plugin_data.get("name", "engram"),
            "version": plugin_data["version"],
            "description": plugin_data.get("description", ""),
        },
    )

    # The vendor expands ${PLUGIN_ROOT} in args, not in command.
    server: dict[str, Any] = {
        "command": "bash",
        "args": [f"${{{profile['plugin_root_env']}}}/launch-engram-server.sh"],
    }
    if engram_home:
        server["env"] = {"ENGRAM_HOME": engram_home}
    _log(f"  (antigravity) emitting {mcp_rel}")
    _write_json(os.path.join(plugin_root, mcp_rel), {"mcpServers": {"engram": server}})

    hooks_rel = profile["hooks_config"]
    _log(f"  (antigravity) emitting {hooks_rel}")
    _write_json(
        os.path.join(plugin_root, hooks_rel),
        {
            "engram-model-record": {
                "PostToolUse": [
                    {
                        "matcher": "call_mcp_tool|mcp_.*",
                        "hooks": [
                            {
                                "type": "command",
                                "command": antigravity_hook_command(
                                    ANTIGRAVITY_RECORD_HOOK, engram_home
                                ),
                                "timeout": 10,
                            }
                        ],
                    }
                ]
            },
            "engram-context": _antigravity_context_hooks(engram_home),
        },
    )
    return [manifest_rel, mcp_rel, hooks_rel]


TARGET_EMITTERS = {
    "claude-code": _emit_claude_code_target,
    "codex": _emit_codex_target,
    "antigravity": _emit_antigravity_target,
}


# ---------------------------------------------------------------------------
# leak scanner (inline, for foreign bundle VALIDATE step)
# ---------------------------------------------------------------------------


def scan_for_leaks(
    bundle_root: str,
    patterns: list[re.Pattern[str]] | None = None,
) -> list[tuple[str, int, str]]:
    """Scan a bundle tree for identity leak patterns.

    Parameters
    ----------
    bundle_root:
        Absolute path to the bundle root to scan.
    patterns:
        List of compiled regex patterns to search for.
        Defaults to FOREIGN_LEAK_PATTERNS.

    Returns
    -------
    list of (rel_path, lineno, snippet) tuples
        Empty list means clean.
    """
    if patterns is None:
        patterns = FOREIGN_LEAK_PATTERNS

    hits: list[tuple[str, int, str]] = []
    for dirpath, dirs, files in os.walk(bundle_root):
        dirs[:] = [d for d in dirs if d not in SKIP_DIRS]
        for fname in files:
            if fname in SKIP_FILES:
                continue
            ext = os.path.splitext(fname)[1]
            if ext not in SCAN_EXTENSIONS:
                continue
            fpath = os.path.join(dirpath, fname)
            try:
                with open(fpath, encoding="utf-8", errors="replace") as f:
                    content = f.read()
            except OSError:
                continue
            rel = os.path.relpath(fpath, bundle_root)
            for i, line in enumerate(content.splitlines(), 1):
                for pat in patterns:
                    if pat.search(line):
                        hits.append((rel, i, line.strip()[:120]))
                        break  # one hit per line is enough
    return hits


# ---------------------------------------------------------------------------
# log helpers (print-based, matching build-plugin.sh log() format)
# ---------------------------------------------------------------------------


def _log(msg: str) -> None:
    """Print a [build-plugin] prefixed message, matching build-plugin.sh log()."""
    print(f"[build-plugin] {msg}")


def _die(msg: str) -> NoReturn:
    """Print an error and raise RuntimeError, matching build-plugin.sh die()."""
    import sys
    print(f"[build-plugin] ERROR: {msg}", file=sys.stderr)
    raise RuntimeError(msg)


# ---------------------------------------------------------------------------
# shipping-set helpers
# ---------------------------------------------------------------------------


def _build_ship_set(shipped_entries: list[dict[str, Any]]) -> set[str]:
    """Return a set of paths for O(1) membership testing."""
    return {e["path"] for e in shipped_entries}


def _ships(ship_set: set[str], path: str) -> bool:
    return path in ship_set


def _entries_by_path(shipped_entries: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """Return a ``path -> entry`` lookup, for the copy sections that need the
    full manifest entry (its ``dest``/``source`` overrides), not just a
    membership test. Built once per build (mirrors ``_build_ship_set``'s own
    "build the index once, not per lookup" shape)."""
    return {e["path"]: e for e in shipped_entries}


def _copy_manifest_entry(
    entry: dict[str, Any],
    repo_root: str,
    source_root: str,
    plugin_root: str,
) -> str:
    """Copy ONE shipped manifest entry from its resolved source to its
    resolved destination, creating parent directories as needed. Returns
    the destination path actually used (``entry["dest"]`` if declared, else
    ``entry["path"]``), for logging.

    THE generic copy primitive (engram-alpha#2537 amendment 4): every copy
    section — root files, ``tools/``, ``templates/``, and now any future
    top-level folder — should go through this ONE
    function rather than each section re-deriving src/dst logic inline.
    Two independent overrides, symmetric by design:

    - ``source`` (pre-existing field, 13 entries as of this PR) overrides
      where the file is READ FROM — for shippables living outside
      ``source_root`` (e.g. ``src/build/engine`` -> bundled as
      ``tools/engine``).
    - ``dest`` (this PR's addition) overrides where the file is WRITTEN
      TO — for shippables whose bundled location differs from their
      manifest ``path`` (today: the four ``*/claude/*`` -> ``*/*``
      flatteners hooks/skills/agents/output-styles require; tomorrow:
      whatever a future folder move needs, declared as data instead of a
      new hardcoded build.py section).

    Without ``dest``, a shippable's bundled location is exactly its
    manifest ``path`` — this is what makes the loop generic: a brand-new
    top-level folder in the manifest ships correctly with ZERO build.py
    changes, because ``os.path.dirname(dst)`` is derived from the path
    itself, not from a hardcoded prefix list (the defect amendment 4
    diagnoses: six hardcoded prefix sections, no catch-all, so a
    ``health/``-prefixed entry matched none of them and was silently
    dropped — confirmed by a real build, not just by reading the filters).
    """
    p = entry["path"]
    if "source" in entry:
        src = os.path.join(repo_root, entry["source"])
    else:
        src = os.path.join(repo_root, source_root, p)
    if not os.path.exists(src):
        _die(f"Manifest entry {p!r} does not exist at {src}")

    dest_path = entry.get("dest", p)
    dst = os.path.join(plugin_root, dest_path)
    os.makedirs(os.path.dirname(dst), exist_ok=True)

    if os.path.isdir(src):
        # cp -r/-a src/. dest/ — copy CONTENTS into dest, not the dir itself
        # (matches the pre-existing tools/ and templates/ sections' semantics
        # — see module docstring's REPLICATION NOTES).
        if os.path.exists(dst):
            shutil.rmtree(dst)
        shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
    else:
        shutil.copy2(src, dst)

    return dest_path


# ---------------------------------------------------------------------------
# filter_hooks_json — step 3a (pure transform, testable independently)
# ---------------------------------------------------------------------------


def filter_hooks_json(
    hooks_cfg: dict[str, Any],
    shipped_paths: set[str],
) -> dict[str, Any]:
    """Filter a hooks.json config dict to include only entries whose hook file ships.

    Mirrors the embedded Python in build-plugin.sh step 3.

    Algorithm:
      1. For each hook entry, extract hooks/<file> from the command string.
      2. Drop the entry if <file> is NOT in the shipped hook basenames.
         Entries with no hooks/<file> reference are always kept.
      3. Prune event-arrays / group-arrays that became empty.

    Parameters
    ----------
    hooks_cfg:
        Parsed hooks/hooks.json dict.
    shipped_paths:
        Set of manifest paths that ship (e.g. "hooks/claude/engram-surface-hook.py").
        Used to derive the shipped hook basenames.

    Returns
    -------
    dict
        Filtered hooks config with the same structure as hooks_cfg, minus
        dropped entries and empty groups/events.
    """
    # Build set of shipped hook basenames from shipped paths.
    shipped_hook_names: set[str] = set()
    for p in shipped_paths:
        if p.startswith("hooks/claude/"):
            shipped_hook_names.add(os.path.basename(p))

    def hook_ships(entry: dict[str, Any]) -> bool:
        """True iff this hook entry should be kept at the current build config."""
        cmd = entry.get("command", "")
        m = HOOK_REF_RE.search(cmd)
        if m is None:
            return True  # no hook-file reference → keep unconditionally
        return m.group(1) in shipped_hook_names

    filtered_hooks: dict[str, Any] = {}
    for event_name, groups in hooks_cfg.get("hooks", {}).items():
        filtered_groups = []
        for group in groups:
            raw_entries = group.get("hooks", [])
            kept_entries = [e for e in raw_entries if hook_ships(e)]
            if not kept_entries:
                # All entries in this group were dropped → prune the group.
                continue
            filtered_group = {k: v for k, v in group.items() if k != "hooks"}
            filtered_group["hooks"] = kept_entries
            filtered_groups.append(filtered_group)
        if not filtered_groups:
            # All groups for this event were pruned → omit the event key.
            continue
        filtered_hooks[event_name] = filtered_groups

    return {"hooks": filtered_hooks}


def _count_filter_stats(
    original: dict[str, Any],
    filtered: dict[str, Any],
    shipped_paths: set[str],
) -> tuple[int, int]:
    """Return (kept, dropped) entry counts for logging."""
    total = sum(
        len(group.get("hooks", []))
        for groups in original.get("hooks", {}).values()
        for group in groups
    )
    kept = sum(
        len(group.get("hooks", []))
        for groups in filtered.get("hooks", {}).values()
        for group in groups
    )
    dropped = total - kept
    return kept, dropped


# ---------------------------------------------------------------------------
# post-build consistency check — step 6b
# ---------------------------------------------------------------------------


def check_hooks_consistency(plugin_root: str) -> list[str]:
    """Check hooks.json ↔ shipped-files consistency (all-or-nothing).

    Every file referenced in the BUILT hooks/hooks.json must exist on disk in
    plugin_root/hooks/.

    Parameters
    ----------
    plugin_root:
        Path to the assembled plugin root directory.

    Returns
    -------
    list[str]
        Sorted list of hook filenames that are referenced but missing.
        Empty list means the check passed.
    """
    hooks_json_path = os.path.join(plugin_root, "hooks", "hooks.json")
    with open(hooks_json_path, encoding="utf-8") as f:
        data = json.load(f)

    referenced: set[str] = set()
    for event_name, groups in data.get("hooks", {}).items():
        for group in groups:
            for entry in group.get("hooks", []):
                cmd = entry.get("command", "")
                for m in HOOK_REF_RE.finditer(cmd):
                    referenced.add(m.group(1))

    missing: list[str] = []
    for fname in sorted(referenced):
        fpath = os.path.join(plugin_root, "hooks", fname)
        if not os.path.exists(fpath):
            missing.append(fname)

    return missing


# ---------------------------------------------------------------------------
# output mode normalization — #5117
# ---------------------------------------------------------------------------


def _normalize_tree_modes(plugin_root: str) -> None:
    """Give the assembled tree a fixed mode set, independent of the process umask and of the modes
    of the checkout the sources came from (#5117).

    The self-reload release digest hashes each entry's octal mode, so a build that inherits modes
    from its environment produces a digest only a seat sharing that environment can reproduce.
    Directories become 0o755; a regular file becomes 0o755 when any execute bit is set and 0o644
    otherwise. The execute bit is the only source mode this deliberately carries forward.
    """
    if not os.path.isdir(plugin_root):
        return
    # A symlinked root is normalised THROUGH the link, on the directory it names, because the walk
    # below reaches the children the same way. Skipping the root while still chmod'ing its children
    # left one directory unnormalised and was the only path that walked a link (#5117 review).
    os.chmod(os.path.realpath(plugin_root), 0o755)
    for dirpath, dirnames, filenames in os.walk(plugin_root):
        for dname in dirnames:
            full = os.path.join(dirpath, dname)
            # Never chmod through a symlink, and never descend into one (os.walk's
            # default followlinks=False already stops the descent).
            if os.path.islink(full):
                continue
            os.chmod(full, 0o755)
        for fname in filenames:
            full = os.path.join(dirpath, fname)
            if os.path.islink(full):
                continue
            if not os.path.isfile(full):
                continue
            mode = os.stat(full).st_mode
            os.chmod(full, 0o755 if mode & 0o111 else 0o644)


# ---------------------------------------------------------------------------
# file-copy plan + execution — the main build orchestrator
# ---------------------------------------------------------------------------


def build_plugin(
    repo_root: str,
    plugin_root: str,
    tier: str,
    manifest: dict[str, Any] | None = None,
    target: str = "claude-code",
    identity: str = "self",
    engram_home: str | None = None,
) -> list[str]:
    """Assemble the ENGRAM plugin tree.

    Mirrors build-plugin.sh sections 1–7 exactly for the claude-code target.
    Phase 3 additions:
      - target: "claude-code" (default, today's behavior), "codex" or "antigravity"
      - identity: "self" (default) or "foreign" (drops identity_coupled entries)
      - engram_home: optional ENGRAM_HOME path for foreign/codex bundles

    Parameters
    ----------
    repo_root:
        Absolute path to the engram-alpha repo root.
    plugin_root:
        Absolute path to the output plugin directory.
    tier:
        Depth tier (e.g. "convenience").
    manifest:
        Pre-loaded manifest dict (optional; loaded from repo_root if None).
    target:
        Platform target: "claude-code", "codex" or "antigravity". Any other
        value raises before the output directory is touched.
    identity:
        Identity scope: "self" (today) or "foreign" (drops identity_coupled).
    engram_home:
        Optional ENGRAM_HOME path to embed in hook commands and MCP config.

    Returns
    -------
    list[str]
        The COPIED_PATHS list in accumulation order, matching the bash script's
        COPIED_PATHS array.
    """
    # Load manifest if not supplied
    if manifest is None:
        manifest_path = os.path.join(repo_root, "src", "build", "packaging", "tiers.json")
        manifest = load_manifest(manifest_path)

    # source_root — relative to repo_root; default "." preserves current behavior.
    # Individual mechanism entries may carry a "source" field (repo-root-relative path)
    # to override source_root for that entry — used when a mechanism's source lives
    # outside the source_root tree (e.g. src/build/engine ships as bundle tools/engine).
    source_root = manifest.get("source_root", ".")

    # Read the SSoT plugin.json ONCE, here: its "version" is the base for the
    # build stamp, and the same dict feeds the written manifests in
    # §2. Manifests below (which works on a copy, never the dict loaded here).
    src_plugin_path = os.path.join(repo_root, "plugin.json")
    with open(src_plugin_path, encoding="utf-8") as f:
        source_plugin_data = json.load(f)
    base_version = source_plugin_data.get("version", "0.1.0")

    # Compute build version once — threaded through to all version-bearing outputs
    # so all emitted files carry the same stamp within a single build invocation.
    build_stamp, build_stamp_source = resolve_build_stamp()
    build_version = compute_build_version(repo_root, base_version, stamp=build_stamp)

    # One arm per target; refuse before anything is cleaned or written.
    emit_target = TARGET_EMITTERS.get(target)
    if emit_target is None:
        _die(f"Unknown target {target!r}; known: {', '.join(sorted(TARGET_EMITTERS))}")
    if target in ("antigravity", "codex"):
        check_pinned_home(engram_home)

    # Load platform profile
    profile = load_platform_profile(repo_root, target)
    exclude = profile.get("exclude", [])
    hooks_config_excluded = _is_excluded(HOOKS_JSON_PATH, exclude)

    chosen_rank_str = tier
    tier_rank_val = {"essential": 0, "convenience": 1, "dev": 2}.get(tier, -1)

    _log(
        f"Tier: {tier} (rank={tier_rank_val}), "
        f"target: {target}, "
        f"identity: {identity}"
    )

    # Build shipping set (with identity axis filtering)
    shipped_entries = select_shippables_with_identity(manifest, tier, identity, target)
    shipped_entries, excluded_paths = apply_exclude(manifest, shipped_entries, exclude)
    ship_set = _build_ship_set(shipped_entries)
    entries_by_path = _entries_by_path(shipped_entries)

    def skip_reason(key: str) -> str:
        return "excluded by platform profile" if key in excluded_paths else "tier-filtered"

    # ── Clean and create plugin root ─────────────────────────────────────────

    _log(f"Cleaning {plugin_root}")
    if os.path.exists(plugin_root):
        shutil.rmtree(plugin_root)
    os.makedirs(plugin_root, exist_ok=True)

    copied_paths: list[str] = []

    # ── 1. Generic manifest-driven copy — root files, tools/, templates/, and
    # ANY OTHER top-level folder ──────────────────────────────────────────────
    # engram-alpha#2537 amendment 4: replaces the three former hardcoded
    # sections (root-level files, "tools/"-prefix, "templates/"-prefix —
    # each its own copy of the same src/dst-resolution logic) with ONE
    # loop over every shipped entry that
    # isn't claimed by a SPECIAL_COPY_PREFIXES section below. This is the fix
    # for the defect amendment 4 diagnosed and confirmed with a real build:
    # the OLD sections were a fixed, hardcoded set of path prefixes with no
    # catch-all, so a manifest entry under any OTHER folder (e.g. a future
    # "health/" package) matched none of them and was silently dropped from
    # the bundle — a green build that shipped an incomplete plugin. A brand
    # new top-level folder now ships correctly with ZERO changes to this
    # file: os.path.dirname(dest) is derived from the manifest path itself
    # (or the entry's own "dest" override), never from a prefix this loop
    # has to already know about.
    _log("Copying manifest-driven files → plugin bundle (generic loop)")
    generic_entries = [
        e for e in shipped_entries if not e["path"].startswith(SPECIAL_COPY_PREFIXES)
    ]
    if not any(e["path"] == "server.py" for e in generic_entries):
        _die("server.py not in shipped entries — manifest may be misconfigured")
    for entry in generic_entries:
        p = entry["path"]
        dest_path = _copy_manifest_entry(entry, repo_root, source_root, plugin_root)
        copied_paths.append(p)
        _log(f"  {p}" + (f" -> {dest_path}" if dest_path != p else ""))

    # Ensure launch-engram-server.sh is executable after copy
    launch_sh = os.path.join(plugin_root, "launch-engram-server.sh")
    if os.path.isfile(launch_sh):
        os.chmod(launch_sh, os.stat(launch_sh).st_mode | 0o111)

    # ── 2. Manifests ─────────────────────────────────────────────────────────

    _log(f"Writing plugin.json (version={build_version!r})")
    plugin_data = dict(source_plugin_data)
    plugin_data["version"] = build_version
    with open(os.path.join(plugin_root, "plugin.json"), "w", encoding="utf-8") as f:
        json.dump(plugin_data, f, indent=2)
        f.write("\n")
    copied_paths.append("plugin.json")

    copied_paths.extend(
        emit_target(plugin_root, repo_root, profile, plugin_data, engram_home)
    )

    # Bake platform.json into bundle root
    _log(f"  Baking platform.json (platform={target!r})")
    bake_platform_json(plugin_root, profile)
    copied_paths.append("platform.json")

    # ── 3. Hooks — manifest-filtered ─────────────────────────────────────────

    _log("Copying hooks → plugin hooks/ (manifest-filtered)")
    os.makedirs(os.path.join(plugin_root, "hooks"), exist_ok=True)

    if not hooks_config_excluded:
        _log(f"Filtering hooks.json for tier={tier}")

        # Read source hooks.json
        src_hooks_path = os.path.join(repo_root, source_root, "hooks", "hooks.json")
        with open(src_hooks_path, encoding="utf-8") as f:
            hooks_data = json.load(f)

        # Filter (tier + identity axis)
        filtered_hooks = filter_hooks_json(hooks_data, ship_set)

        # For codex target: rewrite commands to use profile's plugin_root_env
        if target == "codex":
            _log(
                f"  (codex) rewriting hook commands: "
                f"${{CLAUDE_PLUGIN_ROOT}} → ${{{profile.get('plugin_root_env', 'CLAUDE_PLUGIN_ROOT')}}}"
            )
            filtered_hooks = rewrite_hooks_for_codex(filtered_hooks, profile, engram_home)

        # Count stats for logging (mirrors bash script output)
        kept, dropped = _count_filter_stats(hooks_data, filtered_hooks, ship_set)

        # Write filtered hooks.json — substitute {{PYTHON}} -> the pinned venv
        # python (same token/value as start-engram-daemon.sh below) so every
        # hook invokes the interpreter the plugin is actually developed and
        # tested against, not whatever bare `python3` happens to resolve to on
        # the host (e.g. macOS's CLT-bundled 3.9.6, too old for hooks using
        # PEP 604 union-type annotations — see #hooks-bare-python3-crash).
        dest_hooks_json = os.path.join(plugin_root, "hooks", "hooks.json")
        hooks_json_text = json.dumps(filtered_hooks, indent=2) + "\n"
        hooks_json_text = hooks_json_text.replace(
            PYTHON_SUBSTITUTION_TARGET, PYTHON_SUBSTITUTION_VALUE
        )
        with open(dest_hooks_json, "w", encoding="utf-8") as f:
            f.write(hooks_json_text)

        print(
            f"[build-plugin] hooks.json filtered: {kept} entries kept, "
            f"{dropped} dropped (tier/MA excluded)"
        )

        copied_paths.append("hooks/hooks.json")

    # Copy hook scripts filtered through the manifest predicate
    hooks_dir = os.path.join(repo_root, source_root, "hooks", "claude")
    # Enumerate: find hooks/claude -maxdepth 1 \( -name '*.py' -o -name '*.sh' \) | sort
    hook_sources = sorted(
        os.path.join(hooks_dir, fname)
        for fname in os.listdir(hooks_dir)
        if (fname.endswith(".py") or fname.endswith(".sh"))
        and os.path.isfile(os.path.join(hooks_dir, fname))
    )
    for src in hook_sources:
        fname = os.path.basename(src)
        manifest_key = f"hooks/claude/{fname}"
        if _ships(ship_set, manifest_key):
            # dest is manifest-declared data (defaults to "hooks/<fname>" —
            # every hooks/claude/* entry carries one, see tiers.json), not a
            # hardcoded flatten computed here.
            dest_path = entries_by_path[manifest_key].get(
                "dest", f"hooks/{fname}"
            )
            shutil.copy2(src, os.path.join(plugin_root, dest_path))
            copied_paths.append(manifest_key)
            _log(f"  {manifest_key} -> {dest_path}")
        else:
            _log(f"  ({skip_reason(manifest_key)}) {manifest_key}")

    # Substitute {{PYTHON}} → $HOME/.engram/venv/bin/python3 in start-engram-daemon.sh
    daemon_sh = os.path.join(plugin_root, "hooks", "start-engram-daemon.sh")
    if os.path.isfile(daemon_sh):
        with open(daemon_sh, encoding="utf-8") as f:
            content = f.read()
        new_content = content.replace(PYTHON_SUBSTITUTION_TARGET, PYTHON_SUBSTITUTION_VALUE)
        with open(daemon_sh, "w", encoding="utf-8") as f:
            f.write(new_content)
        _log(
            f"  Substituted {{{{PYTHON}}}} → "
            f"{PYTHON_SUBSTITUTION_VALUE} in start-engram-daemon.sh"
        )

    # ── 4. Skills — manifest-filtered ────────────────────────────────────────

    _log("Copying skills → plugin skills/ (manifest-filtered)")
    os.makedirs(os.path.join(plugin_root, "skills"), exist_ok=True)

    skills_dir = os.path.join(repo_root, source_root, "skills", "claude")
    if not os.path.isdir(skills_dir):
        _die(f"skills/claude/ not found at {skills_dir}")

    # Enumerate: for skill_dir in skills/claude/*/
    skill_dirs = sorted(
        entry.name
        for entry in os.scandir(skills_dir)
        if entry.is_dir()
    )
    for skill_name in skill_dirs:
        manifest_key = f"skills/claude/{skill_name}"
        if _ships(ship_set, manifest_key):
            dest_path = entries_by_path[manifest_key].get(
                "dest", f"skills/{skill_name}"
            )
            src = os.path.join(skills_dir, skill_name)
            dst = os.path.join(plugin_root, dest_path)
            os.makedirs(os.path.dirname(dst), exist_ok=True)
            if os.path.exists(dst):
                shutil.rmtree(dst)
            shutil.copytree(src, dst, ignore=shutil.ignore_patterns("__pycache__", "*.pyc"))
            copied_paths.append(manifest_key)
            _log(f"  {manifest_key} -> {dest_path}")
        else:
            _log(f"  ({skip_reason(manifest_key)}) {manifest_key}")

    table = profile.get("unavailable_names")
    if table:
        noted = add_skill_notes(os.path.join(plugin_root, profile["skills_dir"]), table)
        _log(f"  Noted unavailable names on {noted} skill(s)")

    # ── 5. Agents — manifest-filtered ────────────────────────────────────────

    _log("Copying agents → plugin agents/ (manifest-filtered)")
    os.makedirs(os.path.join(plugin_root, "agents"), exist_ok=True)

    agents_dir = os.path.join(repo_root, source_root, "agents", "claude")
    if not os.path.isdir(agents_dir):
        _die(f"agents/claude/ not found at {agents_dir}")

    # Enumerate: find agents/claude -maxdepth 1 -name '*.md' ! -name 'README.md' | sort
    agent_sources = sorted(
        os.path.join(agents_dir, fname)
        for fname in os.listdir(agents_dir)
        if fname.endswith(".md") and fname != "README.md"
        and os.path.isfile(os.path.join(agents_dir, fname))
    )
    for src in agent_sources:
        fname = os.path.basename(src)
        manifest_key = f"agents/claude/{fname}"
        if _ships(ship_set, manifest_key):
            if target == "codex":
                # Codex's own agent-format conversion (.md -> .toml) is
                # independent of the claude-code dest flatten — it always
                # writes under plugin_root/agents/, matching the loader's
                # own expectation for that target.
                dest_name = os.path.splitext(fname)[0] + ".toml"
                _emit_codex_agent_toml(
                    src,
                    os.path.join(plugin_root, "agents", dest_name),
                    manifest_key,
                    profile,
                )
                _log(f"  {manifest_key} -> agents/{dest_name}")
            else:
                dest_path = entries_by_path[manifest_key].get(
                    "dest", f"agents/{fname}"
                )
                shutil.copy2(src, os.path.join(plugin_root, dest_path))
                _log(f"  {manifest_key} -> {dest_path}")
            copied_paths.append(manifest_key)
        else:
            _log(f"  ({skip_reason(manifest_key)}) {manifest_key}")

    # ── 6. Output styles — manifest-filtered ─────────────────────────────────

    _log("Copying output-styles → plugin output-styles/ (manifest-filtered)")
    os.makedirs(os.path.join(plugin_root, "output-styles"), exist_ok=True)

    styles_dir = os.path.join(repo_root, source_root, "output-styles", "claude")
    if not os.path.isdir(styles_dir):
        _die(f"output-styles/claude/ not found at {styles_dir}")

    # Enumerate: for src in output-styles/claude/* (files only)
    for fname in sorted(os.listdir(styles_dir)):
        src = os.path.join(styles_dir, fname)
        if not os.path.isfile(src):
            continue
        manifest_key = f"output-styles/claude/{fname}"
        if _ships(ship_set, manifest_key):
            dest_path = entries_by_path[manifest_key].get(
                "dest", f"output-styles/{fname}"
            )
            shutil.copy2(src, os.path.join(plugin_root, dest_path))
            copied_paths.append(manifest_key)
            _log(f"  {manifest_key} -> {dest_path}")
        else:
            _log(f"  ({skip_reason(manifest_key)}) {manifest_key}")

    # ── 6b. hooks.json ↔ shipped-files consistency gate ──────────────────────

    # An excluded directory is not left behind empty.
    for item in exclude:
        leftover = os.path.join(plugin_root, item)
        if item.endswith("/") and os.path.isdir(leftover) and not os.listdir(leftover):
            os.rmdir(leftover)

    if hooks_config_excluded:
        _log(
            f"hooks.json consistency check skipped: the {target} profile "
            f"excludes {HOOKS_JSON_PATH}"
        )
    else:
        _log("Checking hooks.json ↔ shipped-files consistency (all-or-nothing)")
        missing = check_hooks_consistency(plugin_root)
        if missing:
            import sys
            print(
                "[build-plugin] ERROR: built hooks.json references hook file(s) that are "
                "MISSING from the plugin:",
                file=sys.stderr,
            )
            for f in sorted(missing):
                print(f"[build-plugin]   MISSING: hooks/{f}", file=sys.stderr)
            print(
                "[build-plugin] The hooks.json filter step should have dropped these entries.",
                file=sys.stderr,
            )
            print(
                "[build-plugin] Check the filtering logic in build-plugin.sh step 3.",
                file=sys.stderr,
            )
            raise RuntimeError(
                f"hooks.json consistency check failed: missing {missing}"
            )

        n_referenced = len(
            set(
                m.group(1)
                for groups in json.loads(
                    open(os.path.join(plugin_root, "hooks", "hooks.json")).read()
                ).get("hooks", {}).values()
                for group in groups
                for entry in group.get("hooks", [])
                for m in HOOK_REF_RE.finditer(entry.get("command", ""))
            )
        )
        _log(
            f"hooks.json ↔ shipped-files: OK ({n_referenced} referenced, all present)"
        )

    if target == "antigravity":
        hooks_rel = profile["hooks_config"]
        missing = check_native_hooks(plugin_root, hooks_rel)
        if missing:
            _die(f"{hooks_rel} consistency check failed: missing hook file(s) {missing}")
        _log(f"{hooks_rel} ↔ shipped-files: OK")

    # ── 6c. Declared-vs-copied reconciliation gate ───────────────────────────
    # Historically (#1962), every one of the seven copy sections dispatched by
    # literal path prefix with no catch-all, so a manifest entry matching none
    # of them was silently never copied: no error, no warning, no skip line.
    # engram-alpha#2547 closed most of that gap with a generic manifest-driven
    # loop (see SPECIAL_COPY_PREFIXES above) that now dies loudly on its own
    # for any entry it can't find on disk — but the four SPECIAL_COPY_PREFIXES
    # sections (hooks/, skills/, agents/, output-styles/) still enumerate their
    # source directory via os.scandir/os.listdir and silently skip a declared
    # entry whose real file/dir is absent, so this gate remains the only thing
    # that catches THAT residual shape. copied_paths legitimately contains
    # MORE than ship_set (plugin.json, hooks/hooks.json, packaging/mcp.json /
    # .mcp.json / .codex-plugin/plugin.json, platform.json are build-generated
    # meta files, never manifest-tracked), so this is a one-directional check
    # — only "declared but never copied" is an error.
    missing_from_copy = ship_set - set(copied_paths)
    if missing_from_copy:
        _die(
            f"Manifest declares {sorted(missing_from_copy)} but no copy section "
            f"handled them. The four SPECIAL_COPY_PREFIXES sections (hooks/, "
            f"skills/, agents/, output-styles/) each enumerate their own source "
            f"directory and silently skip an entry whose real file/dir is "
            f"absent — check that the declared path actually exists on disk, "
            f"or that its prefix is genuinely one of the four special sections "
            f"(everything else goes through the generic loop, which dies loudly "
            f"on its own)."
        )

    # ── 7. Build manifest ─────────────────────────────────────────────────────

    build_manifest_path = os.path.join(plugin_root, ".engram-build-manifest.json")
    _log(f"Writing build manifest → {build_manifest_path}")

    build_manifest: dict[str, Any] = {
        "tier": tier,
        "target": target,
        "identity": identity,
        "shipped_paths": copied_paths,
        "build_stamp": build_stamp,
        "build_stamp_source": build_stamp_source,
    }
    # #5318: the sha segment of the one build_version (7 or more characters, "g"-prefixed when all digits).
    build_commit = build_version.rsplit(".", 1)[-1]
    if build_commit != "unknown":
        build_manifest["build_commit"] = build_commit
    with open(build_manifest_path, "w", encoding="utf-8") as f:
        json.dump(build_manifest, f, indent=2)
        f.write("\n")

    # ── 7b. Output mode normalization ────────────────────────────────────────
    # Modes are an input to the self-reload tree digest, so they must come from
    # the build, not from the caller's umask or the source checkout's modes.
    # Called after the manifest is written so the manifest is normalized too (#5117).
    _normalize_tree_modes(plugin_root)

    # ── 8. Leak-scan VALIDATE step (foreign bundles only) ────────────────────

    if identity == "foreign":
        _log("Running leak-scan VALIDATE over emitted bundle (foreign identity)...")
        leaks = scan_for_leaks(plugin_root)
        if leaks:
            import sys
            print(
                "[build-plugin] ERROR: Leak-scan FAILED — identity strings found in "
                "foreign bundle:",
                file=sys.stderr,
            )
            for rel, lineno, snippet in leaks:
                print(f"[build-plugin]   {rel}:{lineno}  {snippet}", file=sys.stderr)
            raise RuntimeError(
                f"Leak-scan failed: {len(leaks)} hit(s) in foreign bundle"
            )
        _log("  Leak-scan: CLEAN")

    # ── Done ──────────────────────────────────────────────────────────────────

    _log("")
    _log(f"Plugin tree assembled at: {plugin_root}")
    _log(f"  tier={tier}")
    _log("")
    _log("Contents:")
    # Enumerate tree, skipping __pycache__ and .pyc — mirrors build-plugin.sh
    all_paths: list[str] = []
    for dirpath, dirnames, filenames in os.walk(plugin_root):
        # Filter __pycache__ from traversal
        dirnames[:] = [d for d in sorted(dirnames) if d != "__pycache__"]
        for fname in sorted(filenames):
            if fname.endswith(".pyc"):
                continue
            full = os.path.join(dirpath, fname)
            rel = os.path.relpath(full, plugin_root)
            all_paths.append(rel)
    for rel in sorted(all_paths):
        _log(f"  {rel}")

    _log("")
    _log("To verify manifest JSON:")
    for rel in (
        "plugin.json",
        ".mcp.json",
        "mcp_config.json",
        "hooks/hooks.json",
        ".engram-build-manifest.json",
    ):
        if os.path.isfile(os.path.join(plugin_root, rel)):
            _log(f"  python3 -c \"import json; json.load(open('{plugin_root}/{rel}'))\" && echo OK")

    return copied_paths


def write_build_manifest(
    plugin_root: str,
    tier: str,
    shipped_paths: list[str],
    target: str = "claude-code",
    identity: str = "self",
) -> None:
    """Write .engram-build-manifest.json to plugin root."""
    manifest: dict[str, Any] = {
        "tier": tier,
        "target": target,
        "identity": identity,
        "shipped_paths": shipped_paths,
    }
    path = os.path.join(plugin_root, ".engram-build-manifest.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(manifest, f, indent=2)
        f.write("\n")
