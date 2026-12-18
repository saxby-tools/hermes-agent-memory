"""Serve mode: this machine's memory, offered to the other bodies.

One process opens each profile's table and answers over HTTP on the
loopback address. Tailscale Serve publishes that port to the tailnet,
and every call needs a bearer token. A body in remote mode
(the ``remote/`` plugin) forwards its tools and hooks here, so embedding and
fact extraction also run on this machine.

Start it with ``hermes lancedb serve``.

It is a process of its own, not a thread in the gateway. Hermes has
no hook that fires when a gateway starts, and a plugin's
``register()`` runs in every ``hermes`` command, so a listener
started from the plugin would come up late, or more than once.
"""
from __future__ import annotations

import hmac
import json
import logging
import os
import queue
import signal
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any, Callable, Dict, List, Tuple
from urllib.parse import unquote, urlsplit

from ..remote.client import API_PREFIX
from ..remote.profiles import (
    UnknownProfile,
    bound,
    profile_description,
    profile_home,
    profile_names,
)
from .identity import identity_reply, notes_reply, read_skill_files

logger = logging.getLogger(__name__)

DEFAULT_HOST = "127.0.0.1"
DEFAULT_PORT = 11436
DEFAULT_TOKEN_ENV = "LANCEDB_BRAIN_TOKEN"

# A session-end call carries a whole conversation.
MAX_BODY_BYTES = 16 * 1024 * 1024

# Hermes tags a person at the keyboard with the local OS user id. The
# number differs per machine, and recall filters on the tag, so a
# body's tag is swapped for this machine's before it touches a row.
LOCAL_USER_PREFIX = "uid:"

# The fields of a caller's session that a row is tagged with.
CONTEXT_FIELDS = (
    "session_id",
    "platform",
    "agent_context",
    "agent_identity",
    "agent_workspace",
    "user_id",
    "message_index",
)

# Calls answered at once and worked through afterwards, one at a
# time. Extraction waits on the local model for minutes.
BACKGROUND_OPERATIONS = frozenset({"session-end"})

SERVE_SESSION = "serve"
SERVE_PLATFORM = "serve"


class UnknownOperation(LookupError):
    """Raised when a caller asks for an operation the brain lacks."""


class ServeRefused(RuntimeError):
    """Raised when serve mode cannot start safely."""


# -- Operations ------------------------------------------------------
#
# Each takes a provider already bound to the caller's session and the
# request body, and returns the reply body.


def _run_tool(provider, payload: Dict[str, Any]) -> Dict[str, Any]:
    result = provider.handle_tool_call(
        str(payload.get("name") or ""),
        payload.get("args") or {},
    )
    return {"result": result}


def _run_prefetch(provider, payload: Dict[str, Any]) -> Dict[str, Any]:
    text = provider.prefetch_text(str(payload.get("query") or ""))
    return {"text": text}


def _run_sync_turn(provider, payload: Dict[str, Any]) -> Dict[str, Any]:
    provider.sync_turn(
        str(payload.get("user") or ""),
        str(payload.get("assistant") or ""),
        session_id=str(payload.get("session_id") or ""),
    )
    return {"queued": True}


def _run_memory_write(provider, payload: Dict[str, Any]) -> Dict[str, Any]:
    provider.on_memory_write(
        str(payload.get("action") or ""),
        str(payload.get("target") or ""),
        str(payload.get("content") or ""),
        payload.get("metadata") or {},
    )
    return {"queued": True}


def _run_pre_compress(provider, payload: Dict[str, Any]) -> Dict[str, Any]:
    text = provider.on_pre_compress(payload.get("messages") or [])
    return {"text": text}


def _run_session_end(provider, payload: Dict[str, Any]) -> Dict[str, Any]:
    provider.on_session_end(payload.get("messages") or [])
    return {"done": True}


OPERATIONS: Dict[str, Callable[[Any, Dict[str, Any]], Dict[str, Any]]] = {
    "tool": _run_tool,
    "prefetch": _run_prefetch,
    "sync-turn": _run_sync_turn,
    "memory-write": _run_memory_write,
    "pre-compress": _run_pre_compress,
    "session-end": _run_session_end,
}


# What a body copies to be the same agent: notes, skills and shared
# config. Each takes the profile's home and the request body. None
# of them opens the table.
ProfileOperation = Callable[[Path, Dict[str, Any]], Dict[str, Any]]

PROFILE_OPERATIONS: Dict[str, ProfileOperation] = {
    "notes": notes_reply,
    "identity": identity_reply,
    "skill-files": read_skill_files,
}


# -- The brain -------------------------------------------------------


def _new_provider():
    from .provider import LanceDBMemoryProvider

    return LanceDBMemoryProvider()


def _local_user(user_id: str) -> str:
    if not user_id.startswith(LOCAL_USER_PREFIX):
        return user_id

    return f"{LOCAL_USER_PREFIX}{os.getuid()}"


def _context_from(payload: Dict[str, Any]) -> Dict[str, Any]:
    raw = payload.get("context") or {}
    if not isinstance(raw, dict):
        raw = {}

    context = {field: raw.get(field) for field in CONTEXT_FIELDS}
    context["user_id"] = _local_user(str(context.get("user_id") or ""))
    return context


class Brain:
    """Every served profile's memory, with one open store each."""

    def __init__(
        self,
        *,
        homes: Callable[[str], Path] = profile_home,
        names: Callable[[], List[str]] = profile_names,
        scope: Callable[[Path], Any] = bound,
        provider_factory: Callable[[], Any] = _new_provider,
        exclude: Tuple[str, ...] = (),
    ) -> None:
        self._homes = homes
        self._names = names
        self._scope = scope
        self._factory = provider_factory
        self._exclude = frozenset(exclude)
        self._bases: Dict[str, Any] = {}
        self._lock = threading.Lock()
        self._later: queue.Queue = queue.Queue()
        self._worker: threading.Thread | None = None

    def _home(self, profile: str) -> Path:
        if profile in self._exclude:
            raise UnknownProfile(f"profile {profile!r} is not served")

        return self._homes(profile)

    def _base(self, profile: str, home: Path):
        """Return the provider that owns *profile*'s open store."""
        with self._lock:
            base = self._bases.get(profile)
            if base is not None:
                return base

            base = self._factory()
            base.initialize(
                SERVE_SESSION,
                hermes_home=str(home),
                platform=SERVE_PLATFORM,
                agent_context="primary",
                agent_identity=profile,
            )
            self._bases[profile] = base
            logger.info("lancedb brain opened the store for %s", profile)
            return base

    def _answer(
        self,
        profile: str,
        home: Path,
        operation: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        with self._scope(home):
            provider = self._factory()
            provider.adopt(self._base(profile, home), _context_from(payload))
            return OPERATIONS[operation](provider, payload)

    def _work_later(self) -> None:
        while True:
            item = self._later.get()
            if item is None:
                return

            profile, home, operation, payload = item
            try:
                self._answer(profile, home, operation, payload)
            except Exception as exc:
                logger.warning(
                    "lancedb brain %s for %s failed: %s",
                    operation,
                    profile,
                    exc,
                )

    def _queue(self, item: Tuple[str, Path, str, Dict[str, Any]]) -> None:
        with self._lock:
            if self._worker is None or not self._worker.is_alive():
                self._worker = threading.Thread(
                    target=self._work_later,
                    daemon=True,
                    name="lancedb-brain-later",
                )
                self._worker.start()

        self._later.put(item)

    def run(
        self,
        profile: str,
        operation: str,
        payload: Dict[str, Any],
    ) -> Dict[str, Any]:
        """Run one operation on one profile's memory or identity."""
        if operation in PROFILE_OPERATIONS:
            return PROFILE_OPERATIONS[operation](self._home(profile), payload)

        if operation not in OPERATIONS:
            raise UnknownOperation(f"no operation named {operation!r}")

        home = self._home(profile)

        if operation in BACKGROUND_OPERATIONS:
            self._queue((profile, home, operation, payload))
            return {"accepted": True}

        return self._answer(profile, home, operation, payload)

    def profiles(self) -> List[Dict[str, str]]:
        """List the profiles a body may mirror."""
        listing: List[Dict[str, str]] = []

        for name in self._names():
            try:
                home = self._home(name)
            except UnknownProfile:
                continue

            listing.append({
                "name": name,
                "description": profile_description(home),
            })

        return listing

    def close(self) -> None:
        """Finish the queued work and flush every open store."""
        worker = self._worker
        if worker is not None and worker.is_alive():
            self._later.put(None)
            worker.join(timeout=5.0)

        with self._lock:
            bases = list(self._bases.items())
            self._bases = {}

        for profile, base in bases:
            try:
                base.shutdown()
            except Exception as exc:
                logger.warning(
                    "lancedb brain could not close %s: %s",
                    profile,
                    exc,
                )


# -- HTTP ------------------------------------------------------------


class BrainHandler(BaseHTTPRequestHandler):
    """Checks the token, finds the operation, speaks JSON."""

    server_version = "hermes-agent-memory"
    protocol_version = "HTTP/1.1"

    def log_message(self, format: str, *args: Any) -> None:
        logger.debug("lancedb brain %s", format % args)

    def _send(self, status: int, payload: Dict[str, Any]) -> None:
        body = json.dumps(payload, ensure_ascii=False, default=str)
        data = body.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self) -> bool:
        sent = self.headers.get("Authorization") or ""
        expected = f"Bearer {self.server.token}"
        if hmac.compare_digest(sent.encode(), expected.encode()):
            return True

        # The body, if any, was not read, so the connection cannot be
        # reused for another request.
        self.close_connection = True
        self._send(401, {"error": "a bearer token is required"})
        return False

    def _parts(self) -> list[str]:
        path = urlsplit(self.path).path
        if not path.startswith(API_PREFIX + "/"):
            return []

        rest = path[len(API_PREFIX) + 1:]
        return [unquote(part) for part in rest.split("/") if part]

    def _body(self) -> Dict[str, Any] | None:
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            length = -1

        if length < 0 or length > MAX_BODY_BYTES:
            self.close_connection = True
            self._send(413, {"error": "the request body is too large"})
            return None

        raw = self.rfile.read(length) if length else b"{}"
        try:
            payload = json.loads(raw.decode("utf-8"))
        except Exception:
            self._send(400, {"error": "the request body is not JSON"})
            return None

        if not isinstance(payload, dict):
            self._send(400, {"error": "the request body is not an object"})
            return None

        return payload

    def do_GET(self) -> None:
        if not self._authorized():
            return

        if self._parts() == ["health"]:
            self._send(200, {"ok": True})
            return

        if self._parts() == ["profiles"]:
            self._send(200, {"profiles": self.server.brain.profiles()})
            return

        self._send(404, {"error": "not found"})

    def do_POST(self) -> None:
        if not self._authorized():
            return

        payload = self._body()
        if payload is None:
            return

        parts = self._parts()
        if len(parts) != 3 or parts[0] != "p":
            self._send(404, {"error": "not found"})
            return

        _, profile, operation = parts
        try:
            reply = self.server.brain.run(profile, operation, payload)
        except (UnknownProfile, UnknownOperation) as exc:
            self._send(404, {"error": str(exc)})
            return
        except Exception as exc:
            logger.warning(
                "lancedb brain %s for %s failed: %s",
                operation,
                profile,
                exc,
            )
            self._send(500, {"error": str(exc)})
            return

        self._send(200, reply)


class BrainHTTPServer(ThreadingHTTPServer):
    """One thread per call, so a slow recall does not hold the rest."""

    daemon_threads = True

    def __init__(
        self,
        address: Tuple[str, int],
        brain: Brain,
        token: str,
    ) -> None:
        if not token:
            raise ServeRefused(
                "serve mode needs a token; set the variable named by "
                "plugins.lancedb.serve.token_env"
            )

        super().__init__(address, BrainHandler)
        self.brain = brain
        self.token = token


def serve(host: str, port: int, token: str, brain: Brain) -> None:
    """Answer calls until the process is told to stop."""
    server = BrainHTTPServer((host, port), brain, token)

    def _stop(*_: Any) -> None:
        # shutdown() waits for serve_forever, so it cannot run on the
        # thread that serve_forever is blocking.
        threading.Thread(target=server.shutdown, daemon=True).start()

    signal.signal(signal.SIGTERM, _stop)
    signal.signal(signal.SIGINT, _stop)

    logger.info("lancedb brain listening on %s:%s", host, port)
    try:
        server.serve_forever()
    finally:
        server.server_close()
        brain.close()
        logger.info("lancedb brain stopped")
