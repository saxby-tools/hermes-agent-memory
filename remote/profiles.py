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
from typing import Iterator, List

DEFAULT_PROFILE = "default"

HOME_VARIABLE = "HERMES_HOME"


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
