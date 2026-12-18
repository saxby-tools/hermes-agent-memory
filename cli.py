"""``hermes lancedb ...``: commands the plugin adds to the Hermes CLI.

Hermes imports this file while it builds its argument parser, for
the active memory plugin only. Everything heavy is imported inside
the command that needs it, so ``hermes --help`` stays fast.
"""
from __future__ import annotations

import sys

COMMAND_DEST = "lancedb_action"


def _serve(args) -> int:
    from .remote.profiles import read_secret
    from .src.config import load_config
    from .src.server import (
        DEFAULT_HOST,
        DEFAULT_PORT,
        DEFAULT_TOKEN_ENV,
        Brain,
        ServeRefused,
        serve,
    )

    settings = load_config().get("serve") or {}
    host = args.host or settings.get("host") or DEFAULT_HOST
    port = int(args.port or settings.get("port") or DEFAULT_PORT)
    token_env = str(settings.get("token_env") or DEFAULT_TOKEN_ENV)
    exclude = tuple(str(name) for name in settings.get("exclude") or [])

    # Hermes sends the plugin's log lines to the profile's agent.log.
    # This one line goes to the service's own log.
    print(f"lancedb serve: starting on {host}:{port}", file=sys.stderr)

    try:
        serve(host, port, read_secret(token_env), Brain(exclude=exclude))
    except ServeRefused as exc:
        print(f"lancedb serve: {exc}", file=sys.stderr)
        return 1
    except OSError as exc:
        print(
            f"lancedb serve: cannot listen on {host}:{port}: {exc}",
            file=sys.stderr,
        )
        return 1

    return 0


ACTIONS = {
    "serve": _serve,
}


def register_cli(subparser) -> None:
    """Add the plugin's subcommands under ``hermes lancedb``."""
    actions = subparser.add_subparsers(dest=COMMAND_DEST)

    serve_parser = actions.add_parser(
        "serve",
        help="Offer this machine's memory to its other bodies",
    )
    serve_parser.add_argument(
        "--host",
        default="",
        help="Address to listen on (default: plugins.lancedb.serve.host)",
    )
    serve_parser.add_argument(
        "--port",
        type=int,
        default=0,
        help="Port to listen on (default: plugins.lancedb.serve.port)",
    )


def lancedb_command(args) -> None:
    """Run the subcommand Hermes parsed."""
    action = ACTIONS.get(getattr(args, COMMAND_DEST, None) or "")
    if action is None:
        print("usage: hermes lancedb serve [--host HOST] [--port PORT]")
        sys.exit(2)

    sys.exit(action(args))
