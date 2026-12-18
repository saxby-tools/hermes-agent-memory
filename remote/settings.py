"""The body's settings, read from the active profile's config.

A body reads its config through Hermes. It must not import PyYAML:
Hermes ships its own YAML reader, and a body installs no packages.
"""
from __future__ import annotations

import logging
from typing import Any, Dict

logger = logging.getLogger(__name__)

PLUGIN_KEY = "lancedb"

DEFAULT_TOKEN_ENV = "LANCEDB_BRAIN_TOKEN"

# Seconds to wait for the brain on an ordinary call. Recall embeds
# the query over there, which is slow only when its model is cold.
DEFAULT_TIMEOUT = 30.0


def remote_settings() -> Dict[str, Any]:
    """Return ``plugins.lancedb.remote`` with every default filled in."""
    settings: Dict[str, Any] = {}

    try:
        from hermes_cli.config import cfg_get, read_raw_config

        found = cfg_get(
            read_raw_config(),
            "plugins",
            PLUGIN_KEY,
            "remote",
            default={},
        )
    except Exception as exc:
        logger.warning("lancedb could not read the remote settings: %s", exc)
        found = {}

    if isinstance(found, dict):
        settings.update(found)

    mirror = settings.get("mirror")
    if not isinstance(mirror, dict):
        mirror = {}

    rules = mirror.get("rules")
    if not isinstance(rules, list):
        rules = []

    return {
        "url": str(settings.get("url") or "").strip(),
        "token_env": str(settings.get("token_env") or DEFAULT_TOKEN_ENV),
        "timeout": float(settings.get("timeout") or DEFAULT_TIMEOUT),
        "rules": rules,
    }
