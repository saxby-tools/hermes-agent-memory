"""The body note: one local line that says which machine this is.

Every machine that runs the agent is a body. Memory and identity
are shared between bodies. The note is not: it lives in ``BODY.md``
in this machine's Hermes home, nothing syncs it, and it goes into
the system prompt so the agent knows whose files and terminal it
is holding.

A profile's own ``BODY.md`` wins over the one in the root home.
"""
from __future__ import annotations

import logging
from pathlib import Path
from typing import Dict

from .profiles import root_home

logger = logging.getLogger(__name__)

BODY_FILE = "BODY.md"

BODY_HEADING = "# This body"

# A note is one line. A file that grew past this is cut, not dropped.
MAX_NOTE_CHARS = 600

LATE_HEADING = "# Notes changed on the brain just now"

LATE_LEAD = (
    "This chat loaded its memory notes a moment before the change. "
    "Where the two differ, the text below is the right one."
)

LATE_EMPTY = "(now empty)"

PROMPT_BLOCK = (
    "# LanceDB Memory\n"
    "Active. Recall durable workspace memory with lancedb_recall. "
    "Use lancedb_remember when the user explicitly asks you to remember "
    "something important. Use lancedb_read for full content/provenance. "
    "For forgetting, preview candidates with lancedb_forget before "
    "deleting one exact ID."
)


def _note_from(path: Path) -> str:
    try:
        text = path.read_text(encoding="utf-8")
    except FileNotFoundError:
        return ""
    except OSError as exc:
        logger.warning("lancedb could not read %s: %s", path, exc)
        return ""

    lines = []
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        if line.startswith("#"):
            continue
        lines.append(line)

    return " ".join(lines)[:MAX_NOTE_CHARS]


def read_body_note(hermes_home: str | Path) -> str:
    """Return this machine's body note for the profile at *hermes_home*."""
    if hermes_home:
        note = _note_from(Path(hermes_home) / BODY_FILE)
        if note:
            return note

    try:
        root = root_home()
    except Exception as exc:
        logger.debug("lancedb found no root home for the body note: %s", exc)
        return ""

    return _note_from(root / BODY_FILE)


def with_body_note(block: str, hermes_home: str | Path) -> str:
    """Return *block* with the body note under it, when there is one."""
    note = read_body_note(hermes_home)
    if not note:
        return block

    return f"{block}\n\n{BODY_HEADING}\n{note}"


def with_late_notes(block: str, notes: Dict[str, str]) -> str:
    """Return *block* with notes that changed as this chat started.

    Hermes reads the memory files before the provider can refresh
    them, so its own copy in this chat's prompt is one change old.
    """
    if not notes:
        return block

    parts = [block, f"{LATE_HEADING}\n{LATE_LEAD}"]
    for relative, text in notes.items():
        parts.append(f"## {relative}\n{text.strip() or LATE_EMPTY}")

    return "\n\n".join(parts)
