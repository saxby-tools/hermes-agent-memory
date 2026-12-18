"""Remote mode: the plugin for a body that keeps its memory elsewhere.

Install this folder alone on a machine that holds no table:

    hermes plugins install saxby-tools/hermes-agent-memory#remote

It needs nothing beyond Python and Hermes. The full plugin at the
repo root declares LanceDB and an embedding client, and Hermes
treats declared packages as required on every machine that selects
the plugin. A body has no use for them, and a Hermes installed from
a system package cannot add them.

The full plugin imports the shared pieces from here, so the two
never disagree on the wire format or the tool schemas.
"""
from __future__ import annotations

from .provider import RemoteMemoryProvider


def register(ctx) -> None:
    """Register the remote provider with the Hermes plugin context."""
    ctx.register_memory_provider(RemoteMemoryProvider())


__all__ = ["RemoteMemoryProvider", "register"]
