"""Copy who each profile is from the brain to this body.

The brain owns identity. For every profile it serves, a body takes
the notes (``SOUL.md`` and the two memory files), the skills, and the
shared half of ``config.yaml``, and keeps no version of its own. A
profile the body does not have yet is created first, as a copy of the
profile that runs the mirror, so it starts with this machine's own
secrets and memory plugin.

Some settings differ per machine. The body's config lists rules for
those under ``plugins.lancedb.remote.mirror.rules``::

    - when: {terminal.backend: onsite}
      set: {terminal.backend: local}
      env: {SOME_COMMAND: ~/.local/bin/some-command}

A rule applies when every ``when`` key holds that value in the
mirrored config. ``set`` writes config keys. ``env`` writes variables
to the profile's ``.env``; a leading ``~/`` becomes this machine's
home. Rules run in order, each seeing what the ones before it set.

Nothing here reads or writes a secret that came from the brain. The
brain strips them before it replies.

``hermes lancedb mirror`` runs all of it. A new chat also pulls its
own profile's notes, so a note changed on the brain shows at once.
"""
from __future__ import annotations

import base64
import copy
import hashlib
import json
import logging
import os
from pathlib import Path
from typing import Any, Dict, Iterator, List, Tuple

from .client import BrainRefused
from .settings import PLUGIN_KEY

logger = logging.getLogger(__name__)

# The files that say who a profile is. The brain's side
# (``src/identity.py``) reads the same list.
NOTE_FILES = ("SOUL.md", "memories/MEMORY.md", "memories/USER.md")

# The note files Hermes loads before the memory provider starts. A
# change pulled as a chat starts is too late for that chat's own copy
# of them, so the provider shows it the new text another way.
EARLY_NOTE_FILES = ("memories/MEMORY.md", "memories/USER.md")

SKILLS_DIR = "skills"

# Never copied, and never deleted on a body: tool-built trees a skill
# rebuilds for its own machine, and files that may hold secrets.
SKIP_DIRS = frozenset({".git", ".venv", "venv", "node_modules", "__pycache__"})
SKIP_FILES = frozenset({".env", ".DS_Store"})

# A skill folder that holds a file with this name stays on its own
# machine: the brain does not offer it and a body does not touch its
# own copy. For skills that carry a toolchain or a model.
NO_MIRROR_FILE = ".nomirror"

# A skill file larger than this is left alone on both machines.
MAX_FILE_BYTES = 1024 * 1024

# Skill files asked for in one call.
BATCH_FILES = 40

# Where a body remembers which skills manifest it last applied, so an
# unchanged tree costs one comparison, not a hash of every file.
STATE_FILE = ".lancedb-mirror.json"

TEMP_SUFFIX = ".mirror-tmp"

# The key under ``plugins.lancedb.remote`` that holds the rules.
RULES_KEY = "mirror"

HOME_PREFIX = "~/"

EXECUTE_BIT = 0o100
EXECUTABLE_MODE = 0o755
PLAIN_MODE = 0o644


# -- Notes -----------------------------------------------------------


def _write_bytes(path: Path, data: bytes) -> bool:
    """Write *data* to *path* and say whether the file changed."""
    if path.is_file():
        if path.read_bytes() == data:
            return False

    path.parent.mkdir(parents=True, exist_ok=True)
    temp = path.with_name(path.name + TEMP_SUFFIX)
    temp.write_bytes(data)
    os.replace(temp, path)
    return True


def apply_notes(home: Path, notes: Dict[str, Any]) -> List[str]:
    """Make the note files in *home* match *notes*; list what changed."""
    changed: List[str] = []

    for relative in NOTE_FILES:
        if relative not in notes:
            continue

        path = home / relative
        text = notes[relative]

        if text is None:
            if path.is_file():
                path.unlink()
                changed.append(relative)
            continue

        if _write_bytes(path, str(text).encode("utf-8")):
            changed.append(relative)

    return changed


def pull_notes(
    client,
    profile: str,
    home: str | Path,
    *,
    timeout: float | None = None,
) -> List[str]:
    """Fetch one profile's notes from the brain and write them."""
    reply = client.call(profile, "notes", {}, timeout=timeout)
    return apply_notes(Path(home), reply.get("notes") or {})


def read_early_notes(home: str | Path, changed: List[str]) -> Dict[str, str]:
    """Return the new text of each early note file in *changed*.

    A file that was removed comes back as an empty string.
    """
    notes: Dict[str, str] = {}

    for relative in EARLY_NOTE_FILES:
        if relative not in changed:
            continue

        path = Path(home) / relative
        notes[relative] = ""
        if path.is_file():
            notes[relative] = path.read_text(encoding="utf-8")

    return notes


# -- Skills ----------------------------------------------------------


def _manifest_version(manifest: Dict[str, Any]) -> str:
    text = json.dumps(manifest, sort_keys=True)
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _read_state(home: Path) -> Dict[str, Any]:
    try:
        state = json.loads((home / STATE_FILE).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}

    if not isinstance(state, dict):
        return {}

    return state


def _is_unmanaged(relative: str, unmanaged: List[str]) -> bool:
    """Say whether *relative* is one of the folders left alone, or in one."""
    for prefix in unmanaged:
        if relative == prefix:
            return True
        if relative.startswith(prefix + "/"):
            return True

    return False


def _local_skills(root: Path, unmanaged: List[str]) -> Dict[str, Path]:
    """Map each skill file the mirror manages to its path."""
    found: Dict[str, Path] = {}

    for folder, folders, names in os.walk(root):
        here = Path(folder).relative_to(root).as_posix()
        if NO_MIRROR_FILE in names or _is_unmanaged(here, unmanaged):
            folders[:] = []
            continue

        folders[:] = [name for name in folders if name not in SKIP_DIRS]

        for name in names:
            if name in SKIP_FILES:
                continue
            if name.endswith(TEMP_SUFFIX):
                continue

            path = Path(folder) / name
            if path.is_symlink():
                continue
            if not path.is_file():
                continue
            if path.stat().st_size > MAX_FILE_BYTES:
                continue

            found[path.relative_to(root).as_posix()] = path

    return found


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _fetch(
    client,
    profile: str,
    names: List[str],
) -> Iterator[Tuple[str, bytes]]:
    """Yield (name, bytes) for each skill file the brain sends."""
    waiting = list(names)

    while waiting:
        batch = waiting[:BATCH_FILES]
        waiting = waiting[BATCH_FILES:]
        reply = client.call(profile, "skill-files", {"paths": batch})
        files = reply.get("files") or {}

        for relative, encoded in files.items():
            yield str(relative), base64.b64decode(encoded)

        # The brain always sends at least one file it was asked for
        # and can read, so a name comes back in ``left`` only while
        # the list is getting shorter.
        left = [str(name) for name in reply.get("left") or []]
        if left and not files:
            break

        waiting = left + waiting


def _target(root: Path, relative: str) -> Path | None:
    """Return where *relative* goes under *root*, or None if unsafe."""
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

    return root / relative


def _set_mode(path: Path, executable: bool) -> None:
    if not path.is_file():
        return

    is_executable = bool(path.stat().st_mode & EXECUTE_BIT)
    if is_executable == executable:
        return

    path.chmod(EXECUTABLE_MODE if executable else PLAIN_MODE)


def apply_skills(
    client,
    profile: str,
    home: Path,
    manifest: Dict[str, Any],
) -> Dict[str, int]:
    """Make the skills in *home* match the brain's *manifest*."""
    version = _manifest_version(manifest)
    state = _read_state(home)
    if state.get("skills") == version:
        return {"written": 0, "removed": 0}

    root = home / SKILLS_DIR
    wanted = manifest.get("files") or {}
    executable = set(manifest.get("executable") or [])
    unmanaged = [str(name) for name in manifest.get("unmanaged") or []]
    local = _local_skills(root, unmanaged)

    stale = [
        relative
        for relative, digest in wanted.items()
        if relative not in local or _sha256(local[relative]) != digest
    ]

    written = 0
    for relative, data in _fetch(client, profile, stale):
        if relative not in wanted:
            continue
        if _is_unmanaged(relative, unmanaged):
            continue

        target = _target(root, relative)
        if target is None:
            continue

        _write_bytes(target, data)
        written += 1

    for relative in wanted:
        target = _target(root, relative)
        if target is None:
            continue

        _set_mode(target, relative in executable)

    removed = 0
    for relative, path in local.items():
        if relative in wanted:
            continue

        path.unlink()
        removed += 1

    # Remember the manifest only once every file it lists is here,
    # so a fetch cut short is tried again on the next run.
    if set(wanted) <= set(_local_skills(root, unmanaged)):
        state["skills"] = version
        text = json.dumps(state, indent=1) + "\n"
        _write_bytes(home / STATE_FILE, text.encode("utf-8"))

    return {"written": written, "removed": removed}


# -- Config ----------------------------------------------------------


def _lookup(config: Dict[str, Any], dotted: str) -> Any:
    value: Any = config

    for key in dotted.split("."):
        if not isinstance(value, dict):
            return None

        value = value.get(key)

    return value


def _assign(config: Dict[str, Any], dotted: str, value: Any) -> None:
    keys = dotted.split(".")
    target = config

    for key in keys[:-1]:
        if not isinstance(target.get(key), dict):
            target[key] = {}

        target = target[key]

    target[keys[-1]] = copy.deepcopy(value)


def _applies(config: Dict[str, Any], rule: Dict[str, Any]) -> bool:
    when = rule.get("when") or {}

    for dotted, expected in when.items():
        if _lookup(config, str(dotted)) != expected:
            return False

    return True


def translate(config: Dict[str, Any], rules: List[Any]) -> Dict[str, str]:
    """Apply this machine's rules to *config*; return the env to set."""
    env: Dict[str, str] = {}

    for rule in rules:
        if not isinstance(rule, dict):
            continue
        if not _applies(config, rule):
            continue

        for dotted, value in (rule.get("set") or {}).items():
            _assign(config, str(dotted), value)

        for name, value in (rule.get("env") or {}).items():
            env[str(name)] = str(value)

    return env


def merged_config(
    local: Dict[str, Any],
    shared: Dict[str, Any],
    settings: Dict[str, Any],
    *,
    keeps_rules: bool,
) -> Tuple[Dict[str, Any], Dict[str, str]]:
    """Return the config a profile should have here, and its env.

    The brain's shared sections replace the local ones whole. A
    shared section the brain lacks is removed. Everything else stays
    as this machine has it. Only the profile that runs the mirror
    keeps the rules; a copy in another profile would go stale.
    """
    config = copy.deepcopy(local)
    sections = shared.get("sections") or {}

    for name in shared.get("shared") or []:
        if name in sections:
            config[name] = copy.deepcopy(sections[name])
            continue

        config.pop(name, None)

    if not isinstance(config.get("plugins"), dict):
        config["plugins"] = {}

    plugins = config["plugins"]
    for name, items in (shared.get("plugins") or {}).items():
        plugins[name] = list(items)

    if not isinstance(plugins.get(PLUGIN_KEY), dict):
        plugins[PLUGIN_KEY] = {}

    # The memory plugin's own settings are this machine's. A profile
    # that has none yet gets the address the mirror itself uses.
    memory = plugins[PLUGIN_KEY]
    remote = memory.get("remote")
    if not isinstance(remote, dict) or not remote.get("url"):
        memory["remote"] = {
            "url": settings["url"],
            "token_env": settings["token_env"],
        }

    if not keeps_rules:
        memory["remote"].pop(RULES_KEY, None)

    env = translate(config, settings.get("rules") or [])
    return config, env


# -- One profile, then all of them -----------------------------------


def _expanded(value: str) -> str:
    if value.startswith(HOME_PREFIX):
        return str(Path.home() / value[len(HOME_PREFIX):])

    return value


def _apply_env(host, home: Path, env: Dict[str, str]) -> List[str]:
    changed: List[str] = []

    for name, value in env.items():
        value = _expanded(value)
        if not value:
            continue
        if host.read_env_file(home, name) == value:
            continue

        host.write_env(home, name, value)
        changed.append(name)

    return changed


def mirror_profile(
    client,
    host,
    name: str,
    description: str,
    settings: Dict[str, Any],
) -> Dict[str, Any]:
    """Make profile *name* on this body match the brain's."""
    created = False
    if not host.profile_exists(name):
        host.create_profile(name, description)
        created = True

    home = Path(host.profile_home(name))
    reply = client.call(name, "identity", {})

    notes = apply_notes(home, reply.get("notes") or {})
    skills = apply_skills(client, name, home, reply.get("skills") or {})

    local = host.read_config(home)
    config, env = merged_config(
        local,
        reply.get("config") or {},
        settings,
        keeps_rules=name == host.active_profile(),
    )
    config_changed = config != local
    if config_changed:
        host.write_config(home, config)

    # The brain's token is this machine's own secret. Every mirrored
    # profile needs it to reach its memory.
    env = dict(env)
    env.setdefault(settings["token_env"], settings.get("token") or "")

    return {
        "profile": name,
        "created": created,
        "notes": notes,
        "skills": skills,
        "config": config_changed,
        "env": _apply_env(host, home, env),
    }


def mirror_all(client, host, settings: Dict[str, Any]) -> List[Dict[str, Any]]:
    """Mirror every profile the brain serves; one report per profile.

    A profile that fails is reported and the rest carry on. A brain
    that cannot be reached at all raises ``BrainUnreachable``.
    """
    listing = client.get("/profiles")
    reports: List[Dict[str, Any]] = []

    for entry in listing.get("profiles") or []:
        name = str(entry.get("name") or "")
        if not name:
            continue

        description = str(entry.get("description") or "")
        try:
            report = mirror_profile(client, host, name, description, settings)
        except (BrainRefused, OSError, ValueError) as exc:
            logger.warning("lancedb mirror of %s failed: %s", name, exc)
            report = {"profile": name, "error": str(exc)}

        reports.append(report)

    return reports
