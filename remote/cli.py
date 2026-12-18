"""``hermes lancedb ...`` on a body: commands the remote plugin adds.

Hermes imports this file while it builds its argument parser, for
the active memory plugin only. Everything heavy is imported inside
the command that needs it, so ``hermes --help`` stays fast.
"""
from __future__ import annotations

import sys

COMMAND_DEST = "lancedb_action"

# Exit status when the brain cannot be reached: try again later.
# A timer that runs the mirror counts it as a clean exit, so a brain
# that is asleep does not fill the journal with failures.
EXIT_TRY_LATER = 75


def _summary(report) -> str:
    name = report["profile"]
    if "error" in report:
        return f"{name}: FAILED: {report['error']}"

    parts = []
    if report["created"]:
        parts.append("created")
    if report["notes"]:
        parts.append("notes " + ", ".join(report["notes"]))

    skills = report["skills"]
    if skills["written"] or skills["removed"]:
        parts.append(
            f"skills +{skills['written']} -{skills['removed']}"
        )

    if report["config"]:
        parts.append("config")
    if report["env"]:
        parts.append("env " + ", ".join(report["env"]))

    return f"{name}: " + ("; ".join(parts) or "no change")


def _mirror(args) -> int:
    from . import profiles
    from .client import BrainClient, BrainRefused, BrainUnreachable
    from .mirror import mirror_all
    from .settings import remote_settings

    settings = remote_settings()
    if not settings["url"]:
        print(
            "lancedb mirror: set plugins.lancedb.remote.url first",
            file=sys.stderr,
        )
        return 1

    settings["token"] = profiles.read_secret(settings["token_env"])
    client = BrainClient(
        settings["url"],
        settings["token"],
        timeout=settings["timeout"],
    )

    try:
        reports = mirror_all(client, profiles, settings)
    except BrainUnreachable as exc:
        print(f"lancedb mirror: {exc}; nothing changed", file=sys.stderr)
        return EXIT_TRY_LATER
    except BrainRefused as exc:
        print(f"lancedb mirror: {exc}", file=sys.stderr)
        return 1

    failed = False
    for report in reports:
        print(_summary(report))
        failed = failed or "error" in report

    return 1 if failed else 0


ACTIONS = {
    "mirror": _mirror,
}


def register_cli(subparser) -> None:
    """Add the plugin's subcommands under ``hermes lancedb``."""
    actions = subparser.add_subparsers(dest=COMMAND_DEST)
    actions.add_parser(
        "mirror",
        help="Copy every profile's notes, skills and config from the brain",
    )


def lancedb_command(args) -> None:
    """Run the subcommand Hermes parsed."""
    action = ACTIONS.get(getattr(args, COMMAND_DEST, None) or "")
    if action is None:
        print("usage: hermes lancedb mirror")
        sys.exit(2)

    sys.exit(action(args))
