#!/usr/bin/env python3
"""The ONE definition of "is an engramd owner flag on" (engram-alpha#3663, U5 of #2652).

Every `engramd.*_via_owner` flag lives under the `engramd` object of
<ENGRAM_HOME>/config.json. Two questions, one rule:

  * `flag_on(key, config_path)` -- is that ONE key on? The rule:
      - the key is written as the JSON boolean `true` -> ON;
      - the key is written as the JSON boolean `false` -> OFF, even when the key is
        on the default list (this is how a home opts out);
      - the key is written with any other value ("true", "false", 0, 1, null, a list)
        -> OFF, listed or not (a written value is never read as consent);
      - the key is not written -> ON only if it is listed in `DEFAULT_ON`, else OFF.
    A config that is missing is a plain "nothing written": the defaults apply. A
    config that exists but cannot be used (cannot be opened, is a link to a missing target,
    is not a regular file,
    is malformed, is absurdly nested (json raises RecursionError), is not an object,
    or has an `engramd` entry that is not an object) turns EVERY key OFF, defaults
    included: we cannot see an opt-out we cannot read. A usable config with no
    `engramd` entry counts as an empty section: the defaults apply.
  * `any_owner_flag_on(config_path)` -- is ANY key matching `*_via_owner` on, by the
    rule above? The keys looked at are the ones written under `engramd` plus the ones
    in `DEFAULT_ON`, so a listed key that is not written counts as ON here too. Matched
    by PATTERN, so a future hook's flag is covered with no edit here. The owner
    launcher's SessionStart fallback asks this ("does anything on this seat need an
    owner?").

The config read never blocks: a FIFO or other non-regular file is OFF, not a hang (a
hook runs under a timeout). This module imports only the standard library, so it
resolves wherever the plugin root is (never import hook code from here).

CLI (used by hooks/start-engramd-owner.sh): `engramd_owner_flags.py <ENGRAM_HOME>`
prints `on` or `off` on stdout and exits 0; with `--names` it prints the comma-joined names of the
ON flags instead (empty when none); with `--opt-out` it prints the comma-joined DEFAULT_ON keys that
are ON (the ones a notice tells the seat to write `false`; empty when none). A caller that gets anything else (a crash,
no python) cannot tell, and must treat that as ambiguous rather than as off.

U4d's `_owner_reads_enabled` (engram-user-identity-hook.py) calls `flag_on`. New readers
(the U6a stop hook, #3664) must call flag_on; do not write a per-hook reader.
"""

from __future__ import annotations

import json
import os
import stat
import sys

OWNER_FLAG_SUFFIX = "_via_owner"

# Keys that are ON when the config does not say otherwise. Each later flip PR adds one
# line here plus its per-build runs (#2652). A home opts out by writing the key as false.
DEFAULT_ON: frozenset[str] = frozenset({"store_read_reads_via_owner"})

_ABSENT = object()


def _load_engramd(config_path) -> dict | None:
    """The `engramd` object of the config at `config_path`.

    {} when the config file is absent, or usable with no `engramd` entry (nothing is written, so
    the defaults apply). None when the config is present but unusable (every key is then OFF)."""
    try:
        fd = os.open(os.fspath(config_path), os.O_RDONLY | os.O_NONBLOCK)
    except FileNotFoundError:
        # open() follows a link, so a dangling `config.json` link also lands here. A link is a config ENTRY
        # whose content (possibly an opt-out) cannot be read: unusable, every key OFF. Only when nothing is
        # there at all (a missing file, a missing home) is the config absent and the defaults apply.
        try:
            os.lstat(os.fspath(config_path))
        except FileNotFoundError:
            return {}
        except (OSError, TypeError, ValueError):
            return None
        return None
    except (OSError, TypeError, ValueError):
        return None
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            return None
        with os.fdopen(fd, "r", encoding="utf-8") as f:
            fd = -1  # the file object owns it now
            config = json.load(f)
    except (OSError, ValueError, RecursionError):
        return None  # RecursionError: valid but absurdly nested JSON is unusable, not a crash
    finally:
        if fd >= 0:
            os.close(fd)
    if not isinstance(config, dict):
        return None
    section = config.get("engramd", _ABSENT)
    if section is _ABSENT:
        return {}
    return section if isinstance(section, dict) else None


def _key_on(section: dict | None, key) -> bool:
    """The one rule for one key over an already-loaded section (None = unusable config)."""
    if section is None:
        return False
    value = section.get(key, _ABSENT)
    if value is _ABSENT:
        return key in DEFAULT_ON
    return value is True


def flag_on(key: str, config_path) -> bool:
    """True iff `engramd.<key>` is on by the module rule: written `true`, or not written and listed in DEFAULT_ON."""
    return _key_on(_load_engramd(config_path), key)


def owner_flags_on(config_path) -> list[str]:
    """The sorted names of every `*_via_owner` key that is on, over the keys written under `engramd`
    plus DEFAULT_ON (#3823: a refusal names the flags it is about).  Same rule as `flag_on`, so the
    two cannot disagree."""
    section = _load_engramd(config_path)
    if section is None:
        return []
    keys = {k for k in section if isinstance(k, str)} | DEFAULT_ON
    return sorted(
        k for k in keys if k.endswith(OWNER_FLAG_SUFFIX) and _key_on(section, k)
    )


def any_owner_flag_on(config_path) -> bool:
    """True iff any `*_via_owner` key is on (same rule and key set as `owner_flags_on`)."""
    return bool(owner_flags_on(config_path))


def default_on_keys_in_force(config_path) -> list[str]:
    """The sorted DEFAULT_ON keys that are ON for this config: the ones a seat that never opted in
    can turn off by writing them `false`. The one list a notice names for the opt-out (#2652), so no
    notice carries its own copy of DEFAULT_ON. A key the seat wrote `true` itself is on the list only
    if it is also listed; a written-true key outside DEFAULT_ON is the seat's own choice, not a default."""
    return [k for k in owner_flags_on(config_path) if k in DEFAULT_ON]


def main(argv: list[str]) -> int:
    if len(argv) == 3 and argv[2] == "--opt-out":
        print(",".join(default_on_keys_in_force(os.path.join(argv[1], "config.json"))))
        return 0
    if len(argv) == 3 and argv[2] == "--names":
        print(",".join(owner_flags_on(os.path.join(argv[1], "config.json"))))
        return 0
    if len(argv) != 2:
        print("usage: engramd_owner_flags.py <ENGRAM_HOME> [--names|--opt-out]", file=sys.stderr)
        return 2
    print("on" if any_owner_flag_on(os.path.join(argv[1], "config.json")) else "off")
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv))
