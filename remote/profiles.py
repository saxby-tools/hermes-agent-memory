"""The few things serve mode and remote mode ask Hermes.

They sit in one module so the rest of the plugin reads the same
inside Hermes and under the test suite, and so a Hermes release
that moves one of them breaks one file.

Nothing here writes a home path down. Every path comes from Hermes,
which reads ``HERMES_HOME``.
"""
from __future__ import annotations

import os
from contextlib import contextmanager
from pathlib import Path
from typing import Any, Dict, Iterator, List

DEFAULT_PROFILE = "default"

HOME_VARIABLE = "HERMES_HOME"

CONFIG_FILE = "config.yaml"

ENV_FILE = ".env"

ENV_EXPORT_PREFIX = "export "


class UnknownProfile(LookupError):
    """Raised when a caller names a profile this machine does not have."""


def root_home() -> Path:
    """Return the Hermes home that holds every profile."""
    try:
        from hermes_constants import get_default_hermes_root
    except ImportError:
        return Path(os.environ[HOME_VARIABLE]).expanduser()

    return Path(get_default_hermes_root())


def profile_names() -> List[str]:
    """Return every live profile on this machine, ``default`` first."""
    from hermes_cli.profiles import list_profile_names

    return list(list_profile_names())


def profile_home(name: str) -> Path:
    """Return the home of profile *name*, or raise UnknownProfile."""
    from hermes_cli.profiles import get_profile_dir, profile_exists

    try:
        home = Path(get_profile_dir(name))
    except ValueError as exc:
        raise UnknownProfile(str(exc)) from exc

    if not profile_exists(name):
        raise UnknownProfile(f"no profile named {name!r}")

    if not home.is_dir():
        raise UnknownProfile(f"no profile named {name!r}")

    return home


def profile_exists(name: str) -> bool:
    try:
        profile_home(name)
    except UnknownProfile:
        return False

    return True


def active_profile() -> str:
    """Return the name of the profile this process runs as."""
    from hermes_cli.profiles import get_active_profile_name

    return str(get_active_profile_name() or DEFAULT_PROFILE)


def profile_description(home: str | Path) -> str:
    """Return the one-line description Hermes keeps for a profile."""
    try:
        from hermes_cli.profiles import read_profile_meta

        meta = read_profile_meta(Path(home))
    except Exception:
        return ""

    if not isinstance(meta, dict):
        return ""

    return str(meta.get("description") or "")


def create_profile(name: str, description: str = "") -> Path:
    """Create profile *name* as a copy of the active one.

    Hermes copies the active profile's config, ``.env`` and plugins,
    so the new profile starts with this machine's own secrets and
    its own memory plugin. It leaves chat history behind.
    """
    from hermes_cli.profiles import create_profile as hermes_create

    home = hermes_create(
        name,
        clone_config=True,
        no_alias=True,
        description=description or None,
    )
    return Path(home)


@contextmanager
def bound(home: str | Path) -> Iterator[None]:
    """Run a block as the profile at *home*.

    Inside it Hermes reads that profile's config and secrets, so
    one serve process can embed and extract for every profile.
    """
    try:
        from agent.runtime_scope import bind_profile_scope
    except ImportError:
        yield
        return

    with bind_profile_scope(home):
        yield


def read_secret(name: str) -> str:
    """Return the secret *name* for the active profile, or ``""``.

    Hermes keeps each profile's ``.env`` apart in a gateway that
    serves several profiles, so ``os.environ`` alone can miss it.
    """
    if not name:
        return ""

    try:
        from hermes_cli.config import get_env_value
    except ImportError:
        return os.environ.get(name, "")

    try:
        value = get_env_value(name)
    except Exception:
        value = os.environ.get(name)

    return value or ""


def _plain(value: Any) -> Any:
    """Copy a parsed config into plain dicts and lists."""
    if isinstance(value, dict):
        return {str(key): _plain(item) for key, item in value.items()}

    if isinstance(value, (list, tuple)):
        return [_plain(item) for item in value]

    return value


def read_config(home: str | Path) -> Dict[str, Any]:
    """Return the config.yaml in *home* exactly as written."""
    from hermes_cli.config import read_user_config_raw

    return _plain(read_user_config_raw(Path(home) / CONFIG_FILE))


def write_config(home: str | Path, config: Dict[str, Any]) -> None:
    """Write *config* as the config.yaml of the profile at *home*.

    Values that equal a Hermes default are kept as written. Left to
    strip them, Hermes would hand back a config that never matches
    the brain's, and the mirror would rewrite the file on every run.
    """
    from hermes_cli.config import save_config

    with bound(home):
        save_config(config, strip_defaults=False)


def read_env_file(home: str | Path, name: str) -> str:
    """Return *name* as the ``.env`` in *home* sets it, or ``""``.

    It reads the file, not the process: this process already holds
    its own profile's variables, and the question is what another
    profile's file says.
    """
    path = Path(home) / ENV_FILE
    if not path.is_file():
        return ""

    found = ""
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line.startswith(ENV_EXPORT_PREFIX):
            line = line[len(ENV_EXPORT_PREFIX):]

        key, separator, value = line.partition("=")
        if not separator:
            continue
        if key.strip() != name:
            continue

        found = value.strip().strip("\"'")

    return found


def write_env(home: str | Path, name: str, value: str) -> None:
    """Set *name* in the ``.env`` of the profile at *home*."""
    from hermes_cli.config import save_env_value

    with bound(home):
        save_env_value(name, value, env_path=Path(home) / ENV_FILE)
