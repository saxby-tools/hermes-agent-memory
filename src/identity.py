"""Who each profile is, for a body that copies it.

Serve mode hands out three things from a profile's home: its notes
(``SOUL.md`` and the two memory files), its skills, and the shared
half of ``config.yaml``. It never hands out ``.env``, chat history,
or a config key that holds a secret.

The body's side of this is ``remote/mirror.py``.
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

import yaml

from ..remote.mirror import (
    MAX_FILE_BYTES,
    NO_MIRROR_FILE,
    NOTE_FILES,
    SKILLS_DIR,
    SKIP_DIRS,
    SKIP_FILES,
)

CONFIG_FILE = "config.yaml"

# Sections of config.yaml a body takes whole from this machine. The
# rest (gateway, platforms, providers, the memory plugin's own
# settings) belongs to each machine.
SHARED_SECTIONS = (
    "model",
    "agent",
    "memory",
    "terminal",
    "approvals",
    "delegation",
    "auxiliary",
)

# The lists under ``plugins`` a body takes. Plugin code is installed
# per machine, so only the choice of what is on travels.
SHARED_PLUGIN_LISTS = ("enabled", "disabled")

# A config key with one of these words in its name holds a secret
# and never leaves this machine. ``api_key_env`` names a variable,
# which is not a secret, so the suffix is let through.
SECRET_WORDS = frozenset({"key", "token", "secret", "password", "credential"})
ENV_NAME_SUFFIX = "_env"
KEY_WORD_SPLIT = re.compile(r"[_\-.]+")

# One reply carries at most this many bytes of skill files. The body
# asks again for what was left out.
MAX_REPLY_BYTES = 8 * 1024 * 1024

HASH_CHUNK_BYTES = 1024 * 1024

# path -> (mtime, size, sha256): a skills tree is hashed once, then
# only the files that changed.
_HASHES: Dict[str, Tuple[int, int, str]] = {}


# -- Notes -----------------------------------------------------------


def read_notes(home: Path) -> Dict[str, Any]:
    """Return each note file's text, or None for one that is absent."""
    notes: Dict[str, Any] = {}

    for relative in NOTE_FILES:
        path = home / relative
        if not path.is_file():
            notes[relative] = None
            continue

        notes[relative] = path.read_text(encoding="utf-8")

    return notes


# -- Skills ----------------------------------------------------------


def _skill_files(
    home: Path,
    unmanaged: List[str],
) -> Iterator[Tuple[str, Path]]:
    """Yield (relative name, path) for each skill file a body may copy.

    A folder that opts out with a ``.nomirror`` file is not walked.
    Its name is added to *unmanaged*, so a body leaves its own copy
    of that folder alone too.
    """
    root = home / SKILLS_DIR

    for folder, folders, names in os.walk(root):
        if NO_MIRROR_FILE in names:
            folders[:] = []
            unmanaged.append(Path(folder).relative_to(root).as_posix())
            continue

        folders[:] = sorted(
            name for name in folders if name not in SKIP_DIRS
        )

        for name in sorted(names):
            if name in SKIP_FILES:
                continue

            path = Path(folder) / name
            if path.is_symlink():
                continue
            if not path.is_file():
                continue

            yield path.relative_to(root).as_posix(), path


def _sha256(path: Path, stat: os.stat_result) -> str:
    known = _HASHES.get(str(path))
    if known is not None:
        mtime, size, digest = known
        if mtime == stat.st_mtime_ns and size == stat.st_size:
            return digest

    hasher = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(HASH_CHUNK_BYTES)
            if not chunk:
                break

            hasher.update(chunk)

    digest = hasher.hexdigest()
    _HASHES[str(path)] = (stat.st_mtime_ns, stat.st_size, digest)
    return digest


def skill_manifest(home: Path) -> Dict[str, Any]:
    """List the profile's skill files with a hash of each."""
    files: Dict[str, str] = {}
    executable: List[str] = []
    unmanaged: List[str] = []
    skipped = 0

    for relative, path in _skill_files(home, unmanaged):
        stat = path.stat()
        if stat.st_size > MAX_FILE_BYTES:
            skipped += 1
            continue

        files[relative] = _sha256(path, stat)
        if stat.st_mode & 0o100:
            executable.append(relative)

    return {
        "files": files,
        "executable": executable,
        "unmanaged": sorted(unmanaged),
        "skipped": skipped,
    }


def _skill_path(root: Path, relative: str) -> Path | None:
    """Return the file *relative* names, or None if it may not be read."""
    parts = Path(relative).parts
    if not parts:
        return None
    if Path(relative).is_absolute():
        return None
    if ".." in parts:
        return None
    if SKIP_DIRS.intersection(parts):
        return None
    if parts[-1] in SKIP_FILES:
        return None

    path = root / relative
    if path.is_symlink():
        return None
    if not path.is_file():
        return None
    if not path.resolve().is_relative_to(root.resolve()):
        return None

    for depth in range(1, len(parts)):
        if (root.joinpath(*parts[:depth]) / NO_MIRROR_FILE).exists():
            return None
    if path.stat().st_size > MAX_FILE_BYTES:
        return None

    return path


def read_skill_files(home: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    """Return the skill files a body asked for, base64-encoded.

    ``left`` names the ones that did not fit in this reply. A name
    that may not be read is in neither list.
    """
    root = home / SKILLS_DIR
    files: Dict[str, str] = {}
    left: List[str] = []
    sent = 0

    for relative in payload.get("paths") or []:
        relative = str(relative)
        path = _skill_path(root, relative)
        if path is None:
            continue

        data = path.read_bytes()
        too_much = sent + len(data) > MAX_REPLY_BYTES
        if files and too_much:
            left.append(relative)
            continue

        files[relative] = base64.b64encode(data).decode("ascii")
        sent += len(data)

    return {"files": files, "left": left}


# -- Config ----------------------------------------------------------


def _holds_secret(key: str) -> bool:
    lowered = key.lower()
    if lowered.endswith(ENV_NAME_SUFFIX):
        return False

    words = KEY_WORD_SPLIT.split(lowered)
    return bool(SECRET_WORDS.intersection(words))


def _without_secrets(value: Any) -> Any:
    if isinstance(value, dict):
        return {
            key: _without_secrets(item)
            for key, item in value.items()
            if not _holds_secret(str(key))
        }

    if isinstance(value, list):
        return [_without_secrets(item) for item in value]

    return value


def shared_config(home: Path) -> Dict[str, Any]:
    """Return the part of config.yaml a body takes from this machine."""
    raw: Dict[str, Any] = {}
    path = home / CONFIG_FILE

    if path.is_file():
        with path.open(encoding="utf-8-sig") as handle:
            loaded = yaml.safe_load(handle)

        if isinstance(loaded, dict):
            raw = loaded

    sections = {
        name: _without_secrets(raw[name])
        for name in SHARED_SECTIONS
        if name in raw
    }

    plugins = raw.get("plugins")
    if not isinstance(plugins, dict):
        plugins = {}

    lists = {
        name: [str(item) for item in plugins[name]]
        for name in SHARED_PLUGIN_LISTS
        if isinstance(plugins.get(name), list)
    }

    return {
        "shared": list(SHARED_SECTIONS),
        "sections": sections,
        "plugins": lists,
    }


# -- The calls a body makes ------------------------------------------


def notes_reply(home: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {"notes": read_notes(home)}


def identity_reply(home: Path, payload: Dict[str, Any]) -> Dict[str, Any]:
    return {
        "notes": read_notes(home),
        "skills": skill_manifest(home),
        "config": shared_config(home),
    }
