"""Identity: the brain hands out who a profile is, a body copies it.

The brain is a real server over a folder of profiles. The body is a
second folder, driven through a stand-in for the few things the
mirror asks Hermes: where a profile lives, how to create one, and how
to read and write its config and ``.env``.
"""
from __future__ import annotations

import contextlib
import importlib
import json
import shutil
import threading
from pathlib import Path

import pytest
import yaml

from test_memory_loop import FakeEmbedder, _load_plugin

TOKEN = "test-token"

SECRET = "sk-brain-only-0000"

ANCHOR = "buster"

BRAIN_SAXBY = "http://127.0.0.1:11435/v1"
BODY_SAXBY = "https://brain.example.ts.net:11435/v1"
BODY_BRAIN = "https://brain.example.ts.net:11436"

CLAUDE_ENV = "CLAUDE_COMMAND"

TOKEN_ENV = "LANCEDB_BRAIN_TOKEN"

RULES = [
    {
        "when": {"model.base_url": BRAIN_SAXBY},
        "set": {
            "model.provider": "saxby",
            "model.base_url": BODY_SAXBY,
            "model.key_env": "SAXBY_API_KEY",
        },
    },
    {
        "when": {"terminal.backend": "onsite"},
        "set": {"terminal.backend": "local"},
    },
    {
        "when": {"model.provider": "claude"},
        "env": {CLAUDE_ENV: "~/.local/bin/claude"},
    },
]

BRAIN_CONFIGS = {
    "default": {
        "model": {"provider": "custom", "base_url": BRAIN_SAXBY},
    },
    "buster": {
        "model": {
            "provider": "custom",
            "default": "saxby",
            "base_url": BRAIN_SAXBY,
            "api_key": SECRET,
        },
        "terminal": {"backend": "onsite", "timeout": 180},
        "memory": {"provider": "lancedb"},
        "gateway": {"bot_token": SECRET},
        "plugins": {
            "enabled": ["google", "onsite"],
            "lancedb": {"serve": {"exclude": ["default"]}},
        },
    },
    "fable": {
        "model": {"provider": "claude", "default": "fable"},
        "agent": {"reasoning_effort": "high"},
        "plugins": {"enabled": ["google"]},
    },
}

BODY_ANCHOR_CONFIG = {
    "model": {"provider": "saxby", "base_url": BODY_SAXBY},
    "providers": {"saxby": {"base_url": BODY_SAXBY}},
    "agent": {"reasoning_effort": "low"},
    "plugins": {
        "lancedb": {
            "remote": {
                "url": BODY_BRAIN,
                "token_env": TOKEN_ENV,
                "mirror": {"rules": RULES},
            },
        },
    },
}


def _part(plugin, name):
    return importlib.import_module(f"{plugin.__name__}.{name}")


def _write(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _brain_home(root: Path, name: str) -> Path:
    if name == "default":
        return root

    return root / "profiles" / name


def _make_brain_profile(root: Path, name: str) -> Path:
    home = _brain_home(root, name)
    _write(home / "config.yaml", yaml.safe_dump(BRAIN_CONFIGS[name]))
    _write(home / ".env", f"SAXBY_API_KEY={SECRET}\n")
    _write(home / "SOUL.md", f"I am {name} on the brain.\n")
    _write(home / "memories" / "MEMORY.md", f"{name} likes tea.\n")
    _write(home / "skills" / "notes" / "SKILL.md", f"# {name} notes\n")
    return home


class FakeHost:
    """The body's Hermes: profiles in a folder, config kept as JSON."""

    def __init__(self, root: Path, profiles) -> None:
        self.root = root
        self._profiles = profiles

    def active_profile(self) -> str:
        return ANCHOR

    def profile_home(self, name: str) -> Path:
        return self.root / "profiles" / name

    def profile_exists(self, name: str) -> bool:
        return self.profile_home(name).is_dir()

    def create_profile(self, name: str, description: str = "") -> Path:
        home = self.profile_home(name)
        shutil.copytree(self.profile_home(ANCHOR), home)
        return home

    def read_config(self, home: Path):
        return json.loads((home / "config.json").read_text())

    def write_config(self, home: Path, config) -> None:
        (home / "config.json").write_text(json.dumps(config))

    def read_env_file(self, home: Path, name: str) -> str:
        return self._profiles.read_env_file(home, name)

    def write_env(self, home: Path, name: str, value: str) -> None:
        with (home / ".env").open("a", encoding="utf-8") as handle:
            handle.write(f"{name}={value}\n")


@contextlib.contextmanager
def _no_scope(home):
    yield


@pytest.fixture
def plugin():
    return _load_plugin()


@pytest.fixture
def brain_root(tmp_path):
    root = tmp_path / "brain"
    for name in BRAIN_CONFIGS:
        _make_brain_profile(root, name)

    return root


@pytest.fixture
def client(plugin, brain_root):
    """Serve *brain_root*, all but ``default``, and yield a client."""
    server_mod = _part(plugin, "src.server")
    profiles = _part(plugin, "remote.profiles")

    def homes(name):
        home = _brain_home(brain_root, name)
        if not home.is_dir():
            raise profiles.UnknownProfile(f"no profile named {name!r}")
        return home

    def factory():
        provider = plugin.LanceDBMemoryProvider()
        provider._embedder = FakeEmbedder()
        return provider

    brain = server_mod.Brain(
        homes=homes,
        names=lambda: list(BRAIN_CONFIGS),
        scope=_no_scope,
        provider_factory=factory,
        exclude=("default",),
    )
    server = server_mod.BrainHTTPServer(("127.0.0.1", 0), brain, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    url = f"http://127.0.0.1:{server.server_address[1]}"
    yield _part(plugin, "remote.client").BrainClient(url, TOKEN, timeout=10.0)

    server.shutdown()
    server.server_close()
    brain.close()


@pytest.fixture
def host(plugin, tmp_path):
    """A body that has only the anchor profile, with its own files."""
    root = tmp_path / "body"
    home = root / "profiles" / ANCHOR
    _write(home / "config.json", json.dumps(BODY_ANCHOR_CONFIG))
    _write(home / ".env", f"{TOKEN_ENV}={TOKEN}\nSAXBY_API_KEY=body-key\n")
    _write(home / "SOUL.md", "I am the body's own draft.\n")
    _write(home / "skills" / "old" / "SKILL.md", "# stale\n")
    _write(home / "skills" / "tool" / ".venv" / "pyvenv.cfg", "local\n")
    return FakeHost(root, _part(plugin, "remote.profiles"))


def _settings():
    return {
        "url": BODY_BRAIN,
        "token_env": TOKEN_ENV,
        "token": TOKEN,
        "rules": RULES,
    }


def _body_text(host) -> str:
    """Every byte the body holds, to search for a leaked secret."""
    chunks = []
    for path in sorted(host.root.rglob("*")):
        if path.is_file():
            chunks.append(path.read_text(encoding="utf-8", errors="replace"))

    return "\n".join(chunks)


def test_brain_lists_only_the_profiles_it_serves(client):
    listing = client.get("/profiles")

    assert [entry["name"] for entry in listing["profiles"]] == [
        "buster",
        "fable",
    ]


def test_identity_leaves_secrets_and_heavy_files_behind(
    plugin,
    client,
    brain_root,
):
    mirror = _part(plugin, "remote.mirror")
    home = _brain_home(brain_root, "buster")
    _write(home / "skills" / "tool" / ".venv" / "lib.py", "heavy\n")
    _write(home / "skills" / "tool" / ".env", f"KEY={SECRET}\n")
    too_big = "x" * (mirror.MAX_FILE_BYTES + 1)
    _write(home / "skills" / "tool" / "big.bin", too_big)
    script = home / "skills" / "tool" / "run.sh"
    _write(script, "#!/bin/sh\n")
    script.chmod(0o755)

    reply = client.call("buster", "identity", {})

    assert reply["notes"]["SOUL.md"] == "I am buster on the brain.\n"
    assert reply["notes"]["memories/USER.md"] is None
    assert sorted(reply["skills"]["files"]) == [
        "notes/SKILL.md",
        "tool/run.sh",
    ]
    assert reply["skills"]["executable"] == ["tool/run.sh"]
    assert reply["skills"]["skipped"] == 1
    assert reply["skills"]["unmanaged"] == []

    sections = reply["config"]["sections"]
    assert sections["model"]["base_url"] == BRAIN_SAXBY
    assert "api_key" not in sections["model"]
    assert "gateway" not in sections
    assert reply["config"]["plugins"] == {"enabled": ["google", "onsite"]}
    assert SECRET not in json.dumps(reply)


def test_skill_files_are_read_only_from_the_skills_folder(client):
    reply = client.call(
        "buster",
        "skill-files",
        {
            "paths": [
                "../config.yaml",
                "../.env",
                "/etc/hosts",
                "notes/SKILL.md",
            ],
        },
    )

    assert list(reply["files"]) == ["notes/SKILL.md"]
    assert reply["left"] == []


def test_default_stays_unserved(plugin, client):
    refused = _part(plugin, "remote.client").BrainRefused

    with pytest.raises(refused):
        client.call("default", "identity", {})


def test_mirror_makes_the_body_match_the_brain(plugin, client, host):
    """Gate G3 in small: same soul, same skills, a new profile."""
    mirror = _part(plugin, "remote.mirror")

    reports = mirror.mirror_all(client, host, _settings())

    assert [report["profile"] for report in reports] == ["buster", "fable"]
    assert [report["created"] for report in reports] == [False, True]
    assert not any("error" in report for report in reports)

    buster = host.profile_home("buster")
    assert (buster / "SOUL.md").read_text() == "I am buster on the brain.\n"
    assert (buster / "memories" / "MEMORY.md").read_text() == (
        "buster likes tea.\n"
    )
    assert (buster / "skills" / "notes" / "SKILL.md").is_file()
    assert not (buster / "skills" / "old" / "SKILL.md").exists()
    assert (buster / "skills" / "tool" / ".venv" / "pyvenv.cfg").is_file()

    config = host.read_config(buster)
    assert config["model"] == {
        "provider": "saxby",
        "default": "saxby",
        "base_url": BODY_SAXBY,
        "key_env": "SAXBY_API_KEY",
    }
    assert config["terminal"] == {"backend": "local", "timeout": 180}
    assert config["memory"] == {"provider": "lancedb"}
    assert config["providers"] == BODY_ANCHOR_CONFIG["providers"]
    assert config["plugins"]["enabled"] == ["google", "onsite"]
    assert config["plugins"]["lancedb"]["remote"]["url"] == BODY_BRAIN
    assert config["plugins"]["lancedb"]["remote"]["mirror"] == {
        "rules": RULES,
    }
    assert "serve" not in config["plugins"]["lancedb"]
    assert "agent" not in config

    fable = host.profile_home("fable")
    assert (fable / "SOUL.md").read_text() == "I am fable on the brain.\n"
    fable_config = host.read_config(fable)
    assert fable_config["model"] == {"provider": "claude", "default": "fable"}
    assert fable_config["agent"] == {"reasoning_effort": "high"}
    assert fable_config["plugins"]["lancedb"]["remote"] == {
        "url": BODY_BRAIN,
        "token_env": TOKEN_ENV,
    }
    assert host.read_env_file(fable, TOKEN_ENV) == TOKEN
    assert host.read_env_file(fable, CLAUDE_ENV) == str(
        Path.home() / ".local/bin/claude"
    )
    assert host.read_env_file(buster, CLAUDE_ENV) == ""

    assert not host.profile_exists("default")
    assert SECRET not in _body_text(host)


def test_a_second_mirror_changes_nothing(plugin, client, host):
    mirror = _part(plugin, "remote.mirror")
    mirror.mirror_all(client, host, _settings())

    reports = mirror.mirror_all(client, host, _settings())

    for report in reports:
        assert report["created"] is False
        assert report["notes"] == []
        assert report["skills"] == {"written": 0, "removed": 0}
        assert report["config"] is False
        assert report["env"] == []


def test_a_changed_skill_and_script_mode_reach_the_body(
    plugin,
    client,
    host,
    brain_root,
):
    mirror = _part(plugin, "remote.mirror")
    mirror.mirror_all(client, host, _settings())
    script = _brain_home(brain_root, "buster") / "skills" / "notes" / "go.sh"
    _write(script, "#!/bin/sh\necho hi\n")
    script.chmod(0o755)

    reports = mirror.mirror_all(client, host, _settings())

    assert reports[0]["skills"] == {"written": 1, "removed": 0}
    copied = host.profile_home("buster") / "skills" / "notes" / "go.sh"
    assert copied.read_text() == "#!/bin/sh\necho hi\n"
    assert copied.stat().st_mode & 0o100


def test_a_skill_that_opts_out_stays_on_its_own_machine(
    plugin,
    client,
    host,
    brain_root,
):
    """A ``.nomirror`` file keeps a heavy skill out of the mirror."""
    mirror = _part(plugin, "remote.mirror")
    heavy = _brain_home(brain_root, "buster") / "skills" / "media" / "rescue"
    _write(heavy / ".nomirror", "")
    _write(heavy / "SKILL.md", "# brain's rescue\n")
    _write(heavy / "models" / "weights.txt", "brain weights\n")
    body_copy = host.profile_home("buster") / "skills" / "media" / "rescue"
    _write(body_copy / "SKILL.md", "# body's own rescue\n")

    manifest = client.call("buster", "identity", {})["skills"]
    asked = client.call(
        "buster",
        "skill-files",
        {"paths": ["media/rescue/SKILL.md"]},
    )
    mirror.mirror_all(client, host, _settings())

    assert manifest["unmanaged"] == ["media/rescue"]
    assert not any(name.startswith("media/") for name in manifest["files"])
    assert asked["files"] == {}
    assert (body_copy / "SKILL.md").read_text() == "# body's own rescue\n"
    assert not (body_copy / "models").exists()


def test_a_note_changed_on_the_brain_reaches_the_body(
    plugin,
    client,
    host,
    brain_root,
):
    mirror = _part(plugin, "remote.mirror")
    brain_home = _brain_home(brain_root, "buster")
    body_home = host.profile_home("buster")
    mirror.pull_notes(client, "buster", body_home)

    _write(brain_home / "memories" / "MEMORY.md", "buster likes coffee.\n")
    (brain_home / "SOUL.md").unlink()
    changed = mirror.pull_notes(client, "buster", body_home)

    assert sorted(changed) == ["SOUL.md", "memories/MEMORY.md"]
    assert (body_home / "memories" / "MEMORY.md").read_text() == (
        "buster likes coffee.\n"
    )
    assert not (body_home / "SOUL.md").exists()


def test_a_new_chat_starts_with_the_brains_notes(
    plugin,
    client,
    host,
    monkeypatch,
):
    provider_mod = _part(plugin, "remote.provider")
    monkeypatch.setattr(provider_mod, "remote_settings", _settings)
    monkeypatch.setattr(provider_mod, "client_from", lambda settings: client)
    body_home = host.profile_home("buster")

    provider = provider_mod.RemoteMemoryProvider()
    provider.initialize(
        "session-new",
        hermes_home=str(body_home),
        platform="cli",
        agent_context="primary",
        agent_identity="buster",
    )

    assert (body_home / "SOUL.md").read_text() == "I am buster on the brain.\n"

    # Hermes loaded the memory files before the provider started, so
    # the chat is told the new text through the provider's block.
    block = provider.system_prompt_block()
    assert "# Notes changed on the brain just now" in block
    assert "buster likes tea." in block

    again = provider_mod.RemoteMemoryProvider()
    again.initialize(
        "session-next",
        hermes_home=str(body_home),
        platform="cli",
        agent_context="primary",
        agent_identity="buster",
    )
    assert "Notes changed on the brain" not in again.system_prompt_block()


def test_a_brain_switched_off_leaves_the_body_as_it_was(
    plugin,
    host,
    monkeypatch,
):
    client_mod = _part(plugin, "remote.client")
    mirror = _part(plugin, "remote.mirror")
    provider_mod = _part(plugin, "remote.provider")
    dead = client_mod.BrainClient("http://127.0.0.1:9", TOKEN, timeout=2.0)
    monkeypatch.setattr(provider_mod, "remote_settings", _settings)
    monkeypatch.setattr(provider_mod, "client_from", lambda settings: dead)
    body_home = host.profile_home("buster")

    with pytest.raises(client_mod.BrainUnreachable):
        mirror.mirror_all(dead, host, _settings())

    provider = provider_mod.RemoteMemoryProvider()
    provider.initialize(
        "session-offline",
        hermes_home=str(body_home),
        platform="cli",
        agent_context="primary",
        agent_identity="buster",
    )

    assert (body_home / "SOUL.md").read_text() == (
        "I am the body's own draft.\n"
    )
    assert not host.profile_exists("fable")
