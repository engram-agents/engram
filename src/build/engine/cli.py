"""tools.engine.cli — command-line entry point for the ENGRAM build engine.

Usage:
    python3 -m tools.engine.cli build [--tier T] [--output DIR]
                                      [--target <claude-code|codex|antigravity>]
                                      [--identity <self|foreign>]
                                      [--engram-home PATH]
    python3 -m tools.engine.cli plan <flow>
    python3 -m tools.engine.cli run <flow> [--ack-changeset] [--allow-branch]
    python3 -m tools.engine.cli doctor

Subcommands:
    build   — assemble the ENGRAM plugin tree (Phase 1–3)
    plan    — print the step DAG + current check() state for a flow
    run     — execute a flow until DONE / PAUSED / FAILED
    doctor  — run verify() on every step and print a health table

Exit codes for `run`:
    0  DONE    — all steps satisfied
    3  PAUSED  — waiting for operator action at a step
    1  FAILED  — a step's verify() returned False

Flag-compatible with tools/build-plugin.sh (build subcommand):
    --tier <essential|convenience|dev>   depth tier (default: manifest's default_tier)
    --output <DIR>                        output directory (default: build/plugin)
    --target <claude-code|codex|antigravity>  platform target (default: claude-code)
    --identity <self|foreign>             identity scope (default: self)
    --engram-home <PATH>                  ENGRAM_HOME path for foreign/codex/antigravity bundles
    --help / -h                           show help and exit

Must be run from the repo root (the directory containing server.py).
"""

from __future__ import annotations

import argparse
import json
import os
import sys


# ---------------------------------------------------------------------------
# build subcommand (Phase 1 — unchanged)
# ---------------------------------------------------------------------------


def _usage() -> None:
    print(
        "Usage: python3 -m tools.engine.cli <subcommand> [options]\n"
        "\n"
        "Subcommands:\n"
        "  build   Assemble the ENGRAM Claude Code plugin tree.\n"
        "  plan    Print the step DAG + current check() state for a flow.\n"
        "  run     Execute a flow until DONE, PAUSED, or FAILED.\n"
        "  doctor  Run verify() on every step; print health table.\n"
        "\n"
        "Run `python3 -m tools.engine.cli <subcommand> --help` for per-subcommand help.\n"
        "\n"
        "Exit codes for `run`: 0=DONE  3=PAUSED  1=FAILED\n"
        "\n"
        "The command must be run from the repo root (the directory containing src/engram/server.py).\n"
        "Output is written to build/plugin/ by default — this directory is gitignored.\n"
        "Re-running is safe: the output tree is cleaned and rebuilt each time."
    )


def build_command(args: list[str]) -> int:
    """Execute the 'build' subcommand.  Returns exit code."""
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.engine.cli build",
        add_help=False,
    )
    parser.add_argument("--tier", default=None, metavar="TIER")
    # Retired (#4255): accepted and ignored, announced once per distinct flag below.
    parser.add_argument(
        "--multi-agent",
        dest="retired_flags",
        action="append_const",
        const="--multi-agent",
        help=argparse.SUPPRESS,
    )
    parser.add_argument(
        "--output",
        default=None,
        metavar="DIR",
        help="Output directory (default: build/plugin)",
    )
    parser.add_argument(
        "--target",
        default="claude-code",
        metavar="TARGET",
        help="Platform target: claude-code (default), codex or antigravity",
    )
    parser.add_argument(
        "--identity",
        default="self",
        metavar="IDENTITY",
        help="Identity scope: self (default) or foreign",
    )
    parser.add_argument(
        "--engram-home",
        dest="engram_home",
        default=None,
        metavar="PATH",
        help="ENGRAM_HOME path to embed in hook commands and MCP config",
    )
    parser.add_argument(
        "--allow-branch",
        dest="allow_branch",
        action="store_true",
        help="Allow building from a PR/feature branch (overrides #794's guard; 'dev' and 'main' are always allowed)",
    )
    parser.add_argument(
        "--allow-untagged",
        dest="allow_untagged",
        action="store_true",
        help="Allow building from an untagged commit (overrides #2586/#3092's deploy-tag guard)",
    )
    parser.add_argument("--help", "-h", action="store_true")

    parsed, unknown = parser.parse_known_args(args)

    for flag in dict.fromkeys(parsed.retired_flags or []):
        print(f"{flag} is retired and has no effect (#4255)", file=sys.stderr)

    if unknown:
        print(
            f"[build-plugin] ERROR: Unknown argument(s): {' '.join(unknown)}. "
            "Run with --help for usage.",
            file=sys.stderr,
        )
        return 1

    if parsed.help:
        print(
            "Usage: python3 -m tools.engine.cli build "
            "[--tier <essential|convenience|dev>] [--output DIR]\n"
            "       [--target <claude-code|codex|antigravity>] [--identity <self|foreign>]\n"
            "       [--engram-home PATH]\n"
            "\n"
            "Assembles the ENGRAM plugin tree.\n"
            "\n"
            "Options:\n"
            "  --tier <tier>       Depth tier to build: essential, convenience, or dev.\n"
            "                      Default: the manifest's default_tier (convenience).\n"
            "                      Cumulative: dev includes convenience includes essential.\n"
            "  --output <DIR>      Output directory. Default: build/plugin\n"
            "  --target <TARGET>   Platform target: claude-code (default), codex or antigravity.\n"
            "  --identity <scope>  Identity scope: self (default) or foreign.\n"
            "                      foreign drops identity_coupled entries and runs a\n"
            "                      leak-scan over the emitted bundle.\n"
            "  --engram-home PATH  ENGRAM_HOME path to embed in hook commands and MCP config.\n"
            "  --allow-branch      Allow building from a PR/feature branch (overrides #794's guard; 'dev'/'main' always allowed).\n"
            "  --allow-untagged    Allow building from an untagged commit (overrides #2586/#3092's deploy-tag guard).\n"
            "  --help              Show this help message and exit.\n"
            "\n"
            "Tier filtering uses src/build/packaging/tiers.json as the single source of truth.\n"
            "The build manifest is written to <output>/.engram-build-manifest.json.\n"
            "\n"
            "The command must be run from the repo root (the directory containing src/engram/server.py).\n"
            "Output is written to build/plugin/ by default — this directory is gitignored.\n"
            "Re-running is safe: the output tree is cleaned and rebuilt each time."
        )
        return 0

    # Validate --target
    valid_targets = {"claude-code", "codex", "antigravity"}
    if parsed.target not in valid_targets:
        print(
            f"[build-plugin] ERROR: Unknown --target {parsed.target!r}. "
            f"Valid targets: {', '.join(sorted(valid_targets))}",
            file=sys.stderr,
        )
        return 1

    # Validate --identity
    valid_identities = {"self", "foreign"}
    if parsed.identity not in valid_identities:
        print(
            f"[build-plugin] ERROR: Unknown --identity {parsed.identity!r}. "
            f"Valid values: {', '.join(sorted(valid_identities))}",
            file=sys.stderr,
        )
        return 1

    # Repo root guard: must be run from a directory containing src/engram/server.py
    # (server.py moved from repo root to src/engram/ in Phase 1 of #1093;
    # root-level compat symlink removed in Phase 4).
    repo_root = os.getcwd()
    if not os.path.isfile(os.path.join(repo_root, "src", "engram", "server.py")):
        print(
            f"[build-plugin] ERROR: Must be run from the repo root "
            f"(expected src/engram/server.py at {os.path.join(repo_root, 'src', 'engram', 'server.py')})",
            file=sys.stderr,
        )
        return 1

    # #3092: one shared, fetch-then-check call serves BOTH the #794 branch
    # guard's deploy-tag exception below AND the new #2586-equivalent
    # untagged guard that follows it — a single git round-trip rather than
    # two independent ones. Imported here (not at module top) to avoid
    # import-time failures when --help is used (matching this file's own
    # existing deferred-import convention for engine modules).
    from .deploy_tag import refresh_and_check_deployable_tag_at

    # #5213: the refusal texts below must name the release-candidate path too (text only; the
    # accepting logic lives in refresh_and_check_deployable_tag_at, shared with the other callers).
    _RC_PATH_NOTE = (
        "A release-candidate tag vX.Y.Z-rcN is also deployable, when origin has that tag on this commit and HEAD is on origin/release/X.Y.Z (the tag's own version); if a candidate was refused, the 'deploy-tag: rc candidate ... refused' line printed above names the check that failed."
    )

    import subprocess as _sp
    deployable_tag = refresh_and_check_deployable_tag_at(repo_root)

    # #794 branch guard: refuse builds from PR/feature branches unless --allow-branch is set,
    # OR HEAD is at a deployable tag that is merged history, or an accepted -rcN (#5213) (the #2586/#2711/#3092 exception —
    # mirrors install-local-marketplace.sh's own DEPLOYABLE_ANCESTOR exception).
    # Valid production branches: 'dev' (private dev source) and 'main' (public release branch).
    # git branch --show-current returns "" in detached HEAD — treat as a block (fail safe).
    if not parsed.allow_branch and deployable_tag is None:
        _br = _sp.run(
            ["git", "branch", "--show-current"],
            cwd=repo_root, capture_output=True, text=True,
        ).stdout.strip()
        if not _br or (_br != "dev" and _br != "main"):
            _br_desc = "detached HEAD (not on a named branch)" if not _br else f"branch {_br!r}"
            print(
                f"[build-plugin] ERROR: Source repo is at {_br_desc}, not 'dev' (private dev) or 'main' (public release). "
                "Building from a PR/feature branch can deploy unmerged code. "
                "Pass --allow-branch to override (e.g. for metric-eval checkouts), or check out a "
                "deployable tag (v*/deploy/*) that is merged into origin/dev or origin/main — no flag "
                "needed for that. "
                f"{_RC_PATH_NOTE} "
                "Guard per #794.",
                file=sys.stderr,
            )
            return 1

    # #3092 deploy-tag guard: refuse an untagged (or unmerged-tag) commit
    # unless --allow-untagged is set. Engine-side counterpart to
    # install-local-marketplace.sh's own #2586 guard — before #3092 the
    # engine enforced no such thing.
    if deployable_tag is None and not parsed.allow_untagged:
        _nearest = _sp.run(
            ["git", "describe", "--tags", "--abbrev=0"],
            cwd=repo_root, capture_output=True, text=True,
        ).stdout.strip() or "none"
        print(
            f"[build-plugin] ERROR: HEAD is not a tagged commit (deployable tags = v* and deploy/*; "
            f"nearest by ancestry: {_nearest}). The health-snapshot versioning gate (engram-alpha#2563) "
            "treats tags as the deployable set; snapshots written from untagged code are invisible to it "
            "and can orphan your health history. Rebuild from a tag (fetch --tags origin first if your "
            "tags are stale), or pass --allow-untagged to proceed anyway. "
            f"{_RC_PATH_NOTE} "
            "Guard per #2586/#3092.",
            file=sys.stderr,
        )
        return 1

    manifest_path = os.path.join(repo_root, "src", "build", "packaging", "tiers.json")
    if not os.path.isfile(manifest_path):
        print(
            f"[build-plugin] ERROR: src/build/packaging/tiers.json not found at {manifest_path} "
            "— is PR-1 merged?",
            file=sys.stderr,
        )
        return 1

    # Import engine modules (deferred to avoid import-time failures when --help is used)
    from .manifest import load_manifest, resolve_tier
    from .build import build_plugin

    try:
        manifest = load_manifest(manifest_path)
        tier = resolve_tier(manifest, parsed.tier)
    except (FileNotFoundError, ValueError) as e:
        print(f"[build-plugin] ERROR: {e}", file=sys.stderr)
        return 1

    plugin_root = parsed.output if parsed.output else os.path.join(repo_root, "build", "plugin")

    try:
        build_plugin(
            repo_root=repo_root,
            plugin_root=plugin_root,
            tier=tier,
            manifest=manifest,
            target=parsed.target,
            identity=parsed.identity,
            engram_home=parsed.engram_home,
        )
    except RuntimeError as e:
        # build_plugin already printed the error message
        return 1
    except Exception as e:
        print(f"[build-plugin] ERROR: {e}", file=sys.stderr)
        return 1

    return 0


# ---------------------------------------------------------------------------
# Shared: resolve flow by name
# ---------------------------------------------------------------------------


_FLOW_NAMES = ("upgrade",)


def _resolve_flow(flow_name: str) -> list:
    """Return the step list for a named flow, or raise SystemExit on unknown name."""
    from .flows import upgrade_flow

    if flow_name == "upgrade":
        return upgrade_flow()

    print(
        f"[engine] ERROR: Unknown flow {flow_name!r}. "
        f"Available flows: {', '.join(_FLOW_NAMES)}",
        file=sys.stderr,
    )
    sys.exit(1)


def _build_ctx_from_env() -> dict:
    """Build a minimal context dict from environment / .deployed-version.

    Used by the CLI when no --ctx-file is provided.  Callers may augment.
    """
    from .flows import engram_home as _resolve_engram_home

    engram_home = str(_resolve_engram_home())  # a RELATIVE env value raises ValueError (#3863 6c)
    # source_dir: try .deployed-version first, fallback to cwd
    source_dir = os.getcwd()
    dv_path = os.path.join(engram_home, ".deployed-version")
    if os.path.isfile(dv_path):
        with open(dv_path, encoding="utf-8") as f:
            for line in f:
                if line.startswith("deployed_from="):
                    candidate = line.strip().partition("=")[2]
                    if os.path.isdir(candidate):
                        source_dir = candidate
    return {
        "engram_home": engram_home,
        "source_dir": source_dir,
        "target_sha": "HEAD",
        "ack_changeset": False,
        "allow_branch": False,
    }


# ---------------------------------------------------------------------------
# plan subcommand
# ---------------------------------------------------------------------------


def _steps_and_ctx(flow_name: str):
    """(steps, ctx) for a flow, or None after ONE stderr line when ENGRAM_HOME is a relative path (#3863 6c).

    Both env reads of ENGRAM_HOME (upgrade_flow and _build_ctx_from_env) raise ValueError for a relative
    value. The catch is `except ValueError`, so ANY ValueError from either call prints one `[engine] ERROR:`
    line and returns None, not only that refusal (a `.deployed-version` with invalid UTF-8 raises
    UnicodeDecodeError, a ValueError subclass, and takes the same path). Other exceptions are not caught.
    """
    try:
        steps = _resolve_flow(flow_name)
        ctx = _build_ctx_from_env()
    except ValueError as exc:
        print(f"[engine] ERROR: {exc}", file=sys.stderr)
        return None
    return steps, ctx


def plan_command(args: list[str]) -> int:
    """Execute the 'plan' subcommand.  Returns exit code."""
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.engine.cli plan",
        add_help=False,
    )
    parser.add_argument("flow", nargs="?", default=None)
    parser.add_argument("--help", "-h", action="store_true")

    parsed, unknown = parser.parse_known_args(args)

    if parsed.help or parsed.flow is None:
        print(
            "Usage: python3 -m tools.engine.cli plan <flow>\n"
            "\n"
            "Print the step DAG and current check() state for a flow.\n"
            "\n"
            f"Available flows: {', '.join(_FLOW_NAMES)}\n"
        )
        return 0

    if unknown:
        print(
            f"[engine] ERROR: Unknown argument(s): {' '.join(unknown)}",
            file=sys.stderr,
        )
        return 1

    resolved = _steps_and_ctx(parsed.flow)
    if resolved is None:
        return 1
    steps, ctx = resolved

    from .flows import plan_flow

    plan = plan_flow(steps, ctx)

    print(f"Flow: {parsed.flow}  ({len(plan)} steps)\n")
    print(f"  {'STEP':<35}  {'KIND':<10}  {'SATISFIED':<10}  REQUIRES")
    print(f"  {'-'*35}  {'-'*10}  {'-'*10}  --------")
    for entry in plan:
        satisfied_str = "yes" if entry["satisfied"] else "no"
        if entry["error"]:
            satisfied_str = f"ERROR: {entry['error']}"
        requires_str = ", ".join(entry["requires"]) if entry["requires"] else "(none)"
        print(
            f"  {entry['id']:<35}  {entry['kind']:<10}  {satisfied_str:<10}  {requires_str}"
        )
    print()

    return 0


# ---------------------------------------------------------------------------
# run subcommand
# ---------------------------------------------------------------------------


def run_command(args: list[str]) -> int:
    """Execute the 'run' subcommand.  Returns exit code (0/1/3)."""
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.engine.cli run",
        add_help=False,
    )
    parser.add_argument("flow", nargs="?", default=None)
    parser.add_argument(
        "--ack-changeset",
        dest="ack_changeset",
        action="store_true",
        help="Acknowledge the changeset review (satisfies changeset-reviewed step)",
    )
    parser.add_argument(
        "--allow-branch",
        dest="allow_branch",
        action="store_true",
        help="Allow building from a PR/feature branch (overrides #794's guard; 'dev' and 'main' are always allowed)",
    )
    parser.add_argument(
        "--allow-untagged",
        dest="allow_untagged",
        action="store_true",
        help="Allow building from an untagged commit (overrides #2586/#3092's deploy-tag guard)",
    )
    parser.add_argument("--help", "-h", action="store_true")

    parsed, unknown = parser.parse_known_args(args)

    if parsed.help or parsed.flow is None:
        print(
            "Usage: python3 -m tools.engine.cli run <flow> [--ack-changeset] [--allow-branch] [--allow-untagged]\n"
            "\n"
            "Execute a flow until DONE, PAUSED, or FAILED.\n"
            "\n"
            f"Available flows: {', '.join(_FLOW_NAMES)}\n"
            "\n"
            "Options:\n"
            "  --ack-changeset   Acknowledge the changeset review step.\n"
            "  --allow-branch    Allow building from a PR/feature branch ('dev'/'main' always allowed).\n"
            "  --allow-untagged  Allow building from an untagged commit (overrides #2586/#3092's deploy-tag guard).\n"
            "\n"
            "Exit codes: 0=DONE  3=PAUSED  1=FAILED\n"
        )
        return 0

    if unknown:
        print(
            f"[engine] ERROR: Unknown argument(s): {' '.join(unknown)}",
            file=sys.stderr,
        )
        return 1

    resolved = _steps_and_ctx(parsed.flow)
    if resolved is None:
        return 1
    steps, ctx = resolved
    ctx["ack_changeset"] = bool(parsed.ack_changeset)
    ctx["allow_branch"] = bool(parsed.allow_branch)
    ctx["allow_untagged"] = bool(parsed.allow_untagged)

    from .steps import run_flow, Done, Paused, Failed

    result = run_flow(steps, ctx)

    if isinstance(result, Done):
        print(f"[engine] DONE — flow '{parsed.flow}' completed successfully.")
        return 0

    if isinstance(result, Paused):
        print(f"[engine] PAUSED at step: {result.step_id!r}")
        print()
        print(result.instruction)
        print()
        print("Re-run after the operator action to continue.")
        return 3

    if isinstance(result, Failed):
        print(
            f"[engine] FAILED at step: {result.step_id!r}",
            file=sys.stderr,
        )
        print(f"  Reason: {result.reason}", file=sys.stderr)
        return 1

    # Should not reach here
    print(f"[engine] ERROR: unexpected result type {type(result)}", file=sys.stderr)
    return 1


# ---------------------------------------------------------------------------
# doctor subcommand
# ---------------------------------------------------------------------------


def doctor_command(args: list[str]) -> int:
    """Execute the 'doctor' subcommand.  Returns 0 if all steps verified, 1 otherwise."""
    parser = argparse.ArgumentParser(
        prog="python3 -m tools.engine.cli doctor",
        add_help=False,
    )
    parser.add_argument(
        "flow",
        nargs="?",
        default="upgrade",
        help="Flow to check (default: upgrade)",
    )
    parser.add_argument("--help", "-h", action="store_true")

    parsed, unknown = parser.parse_known_args(args)

    if parsed.help:
        print(
            "Usage: python3 -m tools.engine.cli doctor [flow]\n"
            "\n"
            "Run verify() on every step of the named flow and print a health table.\n"
            "Doctor mode is read-only: it never calls apply() or emits operator instructions.\n"
            "\n"
            f"Available flows: {', '.join(_FLOW_NAMES)}  (default: upgrade)\n"
        )
        return 0

    if unknown:
        print(
            f"[engine] ERROR: Unknown argument(s): {' '.join(unknown)}",
            file=sys.stderr,
        )
        return 1

    resolved = _steps_and_ctx(parsed.flow)
    if resolved is None:
        return 1
    steps, ctx = resolved

    from .steps import run_doctor

    results = run_doctor(steps, ctx)

    all_ok = all(r.satisfied for r in results)

    print(f"Doctor report — flow: {parsed.flow}\n")
    print(f"  {'STEP':<35}  {'STATUS':<10}  DETAIL")
    print(f"  {'-'*35}  {'-'*10}  ------")
    for r in results:
        status = "OK" if r.satisfied else "FAIL"
        detail = r.error or ""
        print(f"  {r.step_id:<35}  {status:<10}  {detail}")
    print()

    if all_ok:
        print("[engine] All steps verified OK.")
        return 0
    else:
        broken = [r.step_id for r in results if not r.satisfied]
        print(
            f"[engine] {len(broken)} step(s) not satisfied: {', '.join(broken)}",
            file=sys.stderr,
        )
        return 1


# ---------------------------------------------------------------------------
# main dispatcher
# ---------------------------------------------------------------------------


def main(argv: list[str] | None = None) -> int:
    """Entry point for python3 -m tools.engine.cli."""
    if argv is None:
        argv = sys.argv[1:]

    if not argv:
        _usage()
        return 0

    if argv[0] in ("--help", "-h"):
        _usage()
        return 0

    if argv[0] == "build":
        return build_command(argv[1:])

    if argv[0] == "plan":
        return plan_command(argv[1:])

    if argv[0] == "run":
        return run_command(argv[1:])

    if argv[0] == "doctor":
        return doctor_command(argv[1:])

    print(
        f"[engine] ERROR: Unknown subcommand: {argv[0]!r}. "
        "Supported subcommands: build, plan, run, doctor",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
