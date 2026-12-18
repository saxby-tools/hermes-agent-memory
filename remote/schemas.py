"""The memory tools a model sees, the same on every body.

The full plugin answers these from its table. A remote body
forwards them. Both read the schemas from this one file.
"""
from __future__ import annotations

import json

try:
    from tools.registry import tool_error
except Exception:  # pragma: no cover - outside Hermes
    def tool_error(message: str) -> str:
        return json.dumps({"error": message})


LANCEDB_RECALL = {
    "name": "lancedb_recall",
    "description": (
        "Recall durable workspace memory from LanceDB. Uses hybrid vector+FTS by default. "
        "Returns memory IDs, snippets, scores, and provenance turn IDs."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "query": {"type": "string", "description": "What to search memory for."},
            "mode": {"type": "string", "enum": ["hybrid", "vector", "fts"]},
            "kind": {"type": "string", "enum": ["fact", "turn", "any"]},
            "category": {"type": "string"},
            "limit": {"type": "integer"},
        },
        "required": ["query"],
    },
}

LANCEDB_REMEMBER = {
    "name": "lancedb_remember",
    "description": "Store a durable fact the user would expect Hermes to remember.",
    "parameters": {
        "type": "object",
        "properties": {
            "content": {"type": "string"},
            "abstract": {"type": "string"},
            "category": {
                "type": "string",
                "enum": ["preference", "entity", "event", "case", "pattern", "general"],
            },
            "tags": {"type": "array", "items": {"type": "string"}},
        },
        "required": ["content"],
    },
}

LANCEDB_READ = {
    "name": "lancedb_read",
    "description": "Read one memory or its provenance turns by ID.",
    "parameters": {
        "type": "object",
        "properties": {
            "id": {"type": "string"},
            "include_provenance": {"type": "boolean"},
        },
        "required": ["id"],
    },
}

LANCEDB_FORGET = {
    "name": "lancedb_forget",
    "description": (
        "Preview or delete a memory. Preview candidates first when the user asks "
        "to forget something by description. Delete requires an exact ID."
    ),
    "parameters": {
        "type": "object",
        "properties": {
            "action": {"type": "string", "enum": ["preview", "delete"]},
            "query": {"type": "string", "description": "Required for preview."},
            "id": {"type": "string", "description": "Required for delete."},
            "limit": {"type": "integer"},
        },
        "required": ["action"],
    },
}

TOOL_SCHEMAS = [
    LANCEDB_RECALL,
    LANCEDB_REMEMBER,
    LANCEDB_READ,
    LANCEDB_FORGET,
]
