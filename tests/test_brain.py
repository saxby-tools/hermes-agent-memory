"""One brain, two bodies: serve mode and remote mode end to end.

Each test starts a real server on a spare loopback port. The local
provider plays the body on the machine that holds the table. The
remote provider plays the body that reaches it over HTTP.
"""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import os
import socket
import sys
import threading
import time
from pathlib import Path

import pytest

from test_memory_loop import FakeEmbedder, _load_plugin

TOKEN = "test-token"

PROFILE = "buster"

WORKSPACE = "hermes"

# A user id no machine running the suite will have, so a recall that
# matches proves the brain swapped it for its own.
OTHER_MACHINE_USER = "uid:4294900000"

FACT = "The staging server is named teacup."

WRITERS_PER_BODY = 8

SETTLE_SECONDS = 5.0

REMOTE_TIMEOUT = 10.0

# Packages a remote body does not have. The remote plugin must load
# with every one of them missing.
BODY_LACKS = ("lancedb", "yaml", "pyarrow")

REMOTE_DIR = Path(__file__).resolve().parents[1] / "remote"


def _module(plugin, name):
    return importlib.import_module(f"{plugin.__name__}.src.{name}")


def _shared(plugin, name):
    return importlib.import_module(f"{plugin.__name__}.remote.{name}")


def _local_user():
    return f"uid:{os.getuid()}"


def _local_body(plugin, home, session_id="session-local"):
    provider = plugin.LanceDBMemoryProvider()
    provider._embedder = FakeEmbedder()
    provider.initialize(
        session_id,
        hermes_home=str(home),
        platform="cli",
        agent_context="primary",
        agent_identity=PROFILE,
        agent_workspace=WORKSPACE,
        user_id=_local_user(),
    )
    return provider


def _remote_body(plugin, url, token=TOKEN, session_id="session-remote"):
    client = _shared(plugin, "client")
    provider = _shared(plugin, "provider").RemoteMemoryProvider()
    provider.initialize(
        session_id,
        hermes_home="",
        platform="desktop",
        agent_context="primary",
        agent_identity=PROFILE,
        agent_workspace=WORKSPACE,
        user_id=OTHER_MACHINE_USER,
    )
    provider._client = client.BrainClient(
        url,
        token,
        timeout=REMOTE_TIMEOUT,
    )
    return provider


def _call(provider, tool, **args):
    return json.loads(provider.handle_tool_call(tool, args))


def _wait_for(check):
    deadline = time.time() + SETTLE_SECONDS
    while time.time() < deadline:
        if check():
            return True
        time.sleep(0.05)
    return False


@contextlib.contextmanager
def _no_scope(home):
    yield


@pytest.fixture
def plugin():
    return _load_plugin()


@pytest.fixture
def brain_url(plugin, tmp_path):
    """Serve *tmp_path* as the profile ``buster`` and yield the URL."""
    server_mod = _module(plugin, "server")
    profiles = _shared(plugin, "profiles")

    def homes(name):
        if name != PROFILE:
            raise profiles.UnknownProfile(f"no profile named {name!r}")
        return tmp_path

    def factory():
        provider = plugin.LanceDBMemoryProvider()
        provider._embedder = FakeEmbedder()
        return provider

    brain = server_mod.Brain(
        homes=homes,
        scope=_no_scope,
        provider_factory=factory,
    )
    server = server_mod.BrainHTTPServer(("127.0.0.1", 0), brain, TOKEN)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()

    yield f"http://127.0.0.1:{server.server_address[1]}"

    server.shutdown()
    server.server_close()
    brain.close()


def test_remote_body_recalls_what_the_local_body_stored(
    plugin,
    brain_url,
    tmp_path,
):
    """Gate G0 in small: one body stores, the other recalls."""
    local = _local_body(plugin, tmp_path)
    remote = _remote_body(plugin, brain_url)

    stored = _call(local, "lancedb_remember", content=FACT)
    assert stored["status"] == "stored"

    recalled = _call(remote, "lancedb_recall", query=FACT)
    assert [row["id"] for row in recalled["results"]] == [stored["id"]]

    local.shutdown()


def test_local_body_recalls_what_the_remote_body_stored(
    plugin,
    brain_url,
    tmp_path,
):
    local = _local_body(plugin, tmp_path)
    remote = _remote_body(plugin, brain_url)

    stored = _call(remote, "lancedb_remember", content=FACT)
    assert stored["status"] == "stored"

    recalled = _call(local, "lancedb_recall", query=FACT)
    assert [row["id"] for row in recalled["results"]] == [stored["id"]]

    repeated = _call(local, "lancedb_remember", content=FACT)
    assert repeated["status"] == "exists"

    local.shutdown()


def test_remote_body_reads_and_forgets(plugin, brain_url):
    remote = _remote_body(plugin, brain_url)

    stored = _call(remote, "lancedb_remember", content=FACT)
    read = _call(remote, "lancedb_read", id=stored["id"])
    assert read["memory"]["content"] == FACT

    preview = _call(remote, "lancedb_forget", action="preview", query=FACT)
    assert preview["candidates"]

    deleted = _call(
        remote,
        "lancedb_forget",
        action="delete",
        id=stored["id"],
    )
    assert deleted["deleted"]["id"] == stored["id"]
    assert _call(remote, "lancedb_recall", query=FACT)["total"] == 0


def test_both_bodies_write_at_once_and_lose_nothing(
    plugin,
    brain_url,
    tmp_path,
):
    """Gate G2: two bodies write to one table at the same time."""
    local = _local_body(plugin, tmp_path)
    remote = _remote_body(plugin, brain_url)
    errors = []
    stored = []
    lock = threading.Lock()

    def write(provider, label, number):
        try:
            reply = _call(
                provider,
                "lancedb_remember",
                content=f"{label} body fact number {number}",
            )
        except Exception as exc:
            with lock:
                errors.append(repr(exc))
            return

        with lock:
            if reply.get("status") == "stored":
                stored.append(reply["id"])
            else:
                errors.append(json.dumps(reply))

    threads = []
    for number in range(WRITERS_PER_BODY):
        threads.append(
            threading.Thread(target=write, args=(local, "local", number))
        )
        threads.append(
            threading.Thread(target=write, args=(remote, "remote", number))
        )
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=30.0)

    assert errors == []
    assert len(set(stored)) == WRITERS_PER_BODY * 2

    # A fresh body must find every row either body stored.
    reader = _local_body(plugin, tmp_path, session_id="session-reader")
    found = reader.store.get_by_ids(stored)
    assert {row["id"] for row in found} == set(stored)

    local.shutdown()
    reader.shutdown()


def test_remote_turns_keep_their_order(plugin, brain_url, tmp_path):
    remote = _remote_body(plugin, brain_url)

    remote.sync_turn("first question", "first answer")
    remote.sync_turn("second question", "second answer")

    reader = _local_body(plugin, tmp_path, session_id="session-reader")

    def turns():
        rows = (
            reader.store.table.search()
            .where("kind = 'turn'")
            .select(["content", "turn_index", "user_id", "session_id"])
            .limit(10)
            .to_list()
        )
        return sorted(rows, key=lambda row: row["turn_index"])

    assert _wait_for(lambda: len(turns()) == 4)

    rows = turns()
    assert [row["turn_index"] for row in rows] == [0, 1, 2, 3]
    assert [row["content"] for row in rows] == [
        "first question",
        "first answer",
        "second question",
        "second answer",
    ]
    assert {row["user_id"] for row in rows} == {_local_user()}
    assert {row["session_id"] for row in rows} == {"session-remote"}

    reader.shutdown()


def test_session_end_extracts_on_the_brain(
    plugin,
    brain_url,
    tmp_path,
    monkeypatch,
):
    provider_mod = _module(plugin, "provider")
    seen = []

    def fake_extract(messages, context):
        seen.append(messages)
        return [
            {
                "content": "The release notes are plain prose.",
                "abstract": "",
                "category": "general",
                "tags": [],
                "evidence": [0],
            }
        ]

    monkeypatch.setattr(provider_mod, "extract", fake_extract)

    remote = _remote_body(plugin, brain_url)
    messages = [
        {"role": "user", "content": "The release notes are plain prose."},
        {"role": "assistant", "content": "ok"},
        {"role": "tool", "content": "a secret the tool printed"},
        {"role": "user", "content": "second"},
        {"role": "assistant", "content": "ok"},
        {"role": "user", "content": "third"},
    ]
    remote.on_session_end(messages)

    def recalled():
        reply = _call(remote, "lancedb_recall", query="release notes")
        return reply["total"] == 1

    assert _wait_for(recalled)

    # The tool output stayed on the body; its place in the list did not.
    assert [message["role"] for message in seen[0]] == [
        message["role"] for message in messages
    ]
    assert seen[0][2]["content"] == ""


def test_brain_switched_off_fails_clearly_and_the_chat_carries_on(plugin):
    """The Mac is unreachable: tools say so, hooks stay quiet."""
    with socket.socket() as spare:
        spare.bind(("127.0.0.1", 0))
        port = spare.getsockname()[1]

    remote = _remote_body(plugin, f"http://127.0.0.1:{port}")

    reply = _call(remote, "lancedb_recall", query=FACT)
    assert "did not answer" in reply["error"]
    assert "Carry on without memory" in reply["error"]

    remote.sync_turn("question", "answer")
    remote.on_memory_write("add", "memory", FACT)
    remote.on_session_end([{"role": "user", "content": "hello"}])
    assert remote.on_pre_compress([{"role": "user", "content": "x"}]) == ""

    remote.queue_prefetch("teacup")
    assert remote.prefetch("teacup") == ""

    remote.shutdown()


def test_brain_refuses_a_wrong_token(plugin, brain_url):
    remote = _remote_body(plugin, brain_url, token="not-the-token")

    reply = _call(remote, "lancedb_recall", query=FACT)
    assert "401" in reply["error"]


def test_brain_refuses_an_unknown_profile(plugin, brain_url):
    remote = _remote_body(plugin, brain_url)
    remote._agent_identity = "nobody"

    reply = _call(remote, "lancedb_recall", query=FACT)
    assert "404" in reply["error"]


def test_brain_keeps_an_excluded_profile_to_itself(plugin, tmp_path):
    server_mod = _module(plugin, "server")
    profiles = _shared(plugin, "profiles")

    brain = server_mod.Brain(
        homes=lambda name: tmp_path,
        scope=_no_scope,
        exclude=("default",),
    )

    with pytest.raises(profiles.UnknownProfile):
        brain.run("default", "prefetch", {"query": FACT})


def test_serve_mode_will_not_start_without_a_token(plugin):
    server_mod = _module(plugin, "server")

    with pytest.raises(server_mod.ServeRefused):
        server_mod.BrainHTTPServer(
            ("127.0.0.1", 0),
            server_mod.Brain(),
            "",
        )


def test_remote_plugin_loads_on_a_body_with_no_extra_packages(monkeypatch):
    """Hermes loads ``remote/`` alone on a body. It must import
    nothing a body lacks, and must not reach into the full plugin."""
    for name in BODY_LACKS:
        monkeypatch.setitem(sys.modules, name, None)

    module_name = "lancedb_remote_body_plugin"
    spec = importlib.util.spec_from_file_location(
        module_name,
        REMOTE_DIR / "__init__.py",
        submodule_search_locations=[str(REMOTE_DIR)],
    )
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, module_name, module)
    spec.loader.exec_module(module)

    registered = []

    class Context:
        def register_memory_provider(self, provider):
            registered.append(provider)

    module.register(Context())

    provider = registered[0]
    assert provider.name == "lancedb"
    assert [tool["name"] for tool in provider.get_tool_schemas()] == [
        "lancedb_recall",
        "lancedb_remember",
        "lancedb_read",
        "lancedb_forget",
    ]
    # No brain is configured in the test home, so it stays off.
    assert provider.is_available() is False


def test_body_note_goes_into_the_prompt(plugin, tmp_path):
    body = _shared(plugin, "body")
    (tmp_path / body.BODY_FILE).write_text(
        "# Body\n\nYou are on the laptop.\n",
        encoding="utf-8",
    )

    local = _local_body(plugin, tmp_path)
    block = local.system_prompt_block()

    assert block.startswith("# LanceDB Memory")
    assert block.endswith(f"{body.BODY_HEADING}\nYou are on the laptop.")

    local.shutdown()
