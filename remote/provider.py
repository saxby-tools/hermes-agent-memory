"""Remote mode: a body that keeps its memory on another machine.

The same tools and hooks as the local provider, each forwarded to
the brain (``server.py``). This body holds no table and no embedder.
Its config is a URL and the name of the variable that holds the
token, in the profile's ``config.yaml``:

    plugins:
      lancedb:
        remote:
          url: https://brain.example.ts.net:11436
          token_env: LANCEDB_BRAIN_TOKEN

When the brain cannot be reached, a memory tool answers with a clear
error and every hook logs and returns, so the chat carries on.
"""
from __future__ import annotations

import logging
import threading
from typing import Any, Dict, List

from agent.memory_provider import MemoryProvider

from .body import PROMPT_BLOCK, with_body_note, with_late_notes
from .client import BrainClient, BrainRefused, BrainUnreachable
from .mirror import pull_notes, read_early_notes
from .profiles import DEFAULT_PROFILE, read_secret
from .schemas import TOOL_SCHEMAS, tool_error
from .settings import remote_settings

logger = logging.getLogger(__name__)

# The brain extracts facts before it answers a pre-compress call, so
# that one call waits as long as the brain's extraction may take
# (EXTRACTION_TIMEOUT in src/extraction.py, 300), and a bit more.
PRE_COMPRESS_TIMEOUT = 330.0

# Seconds prefetch waits for a recall that is still on its way.
PREFETCH_JOIN_TIMEOUT = 2.0

# Seconds a new chat waits for its notes. Short, because the chat
# starts with the notes it already has when the brain is slow.
NOTES_TIMEOUT = 3.0

# Rows a turn adds: one from the user, one from the assistant.
ROWS_PER_TURN = 2

# The roles extraction reads. Everything else is sent as a blank.
SPOKEN_ROLES = frozenset({"user", "assistant"})

UNREACHABLE_HINT = (
    "Memory lives on another machine and it is not answering. "
    "Carry on without memory and tell the user it is unavailable."
)


def spoken_messages(messages: List[Dict[str, Any]]) -> List[Dict[str, str]]:
    """Return *messages* with only what extraction reads.

    Extraction reads the user and assistant text and cites messages
    by position. Tool calls and their output keep their place in
    the list and lose their content, so nothing else leaves this
    machine and every cited position still points at the same turn.
    """
    spoken = []
    for message in messages or []:
        role = str(message.get("role") or "")
        content = ""
        if role in SPOKEN_ROLES:
            content = str(message.get("content") or "")
        spoken.append({"role": role, "content": content})

    return spoken


def client_from(settings: Dict[str, Any]) -> BrainClient:
    """Build the client for the brain the settings name."""
    return BrainClient(
        settings["url"],
        read_secret(settings["token_env"]),
        timeout=settings["timeout"],
    )


class RemoteMemoryProvider(MemoryProvider):
    """Forwards every memory call to the brain."""

    def __init__(self) -> None:
        self._settings: Dict[str, Any] = remote_settings()
        self._client: BrainClient | None = None
        self._session_id: str = ""
        self._hermes_home: str = ""
        self._platform: str = ""
        self._agent_context: str = "primary"
        self._agent_identity: str = ""
        self._agent_workspace: str = ""
        self._user_id: str = ""
        self._message_index: int = 0
        self._late_notes: Dict[str, str] = {}
        self._initialized: bool = False
        self._prefetch_result = ""
        self._prefetch_lock = threading.Lock()
        self._prefetch_thread: threading.Thread | None = None

    @property
    def name(self) -> str:
        return "lancedb"

    def is_available(self) -> bool:
        """Configured? No network call, per the provider contract."""
        return bool(self._settings["url"])

    def unavailable_reason(self) -> str:
        return "Set plugins.lancedb.remote.url to the brain's address."

    def initialize(self, session_id: str, **kwargs) -> None:
        self._settings = remote_settings()
        self._client = client_from(self._settings)
        self._session_id = session_id
        self._hermes_home = str(kwargs.get("hermes_home") or "")
        self._platform = str(kwargs.get("platform") or "")
        self._agent_context = str(kwargs.get("agent_context") or "primary")
        self._agent_identity = str(kwargs.get("agent_identity") or "")
        self._agent_workspace = str(kwargs.get("agent_workspace") or "")
        self._user_id = str(kwargs.get("user_id") or "")
        self._message_index = 0
        self._initialized = True
        logger.info(
            "lancedb remote provider initialized (session=%s, brain=%s)",
            session_id,
            self._client.url or "?",
        )
        self._refresh_notes()

    def _refresh_notes(self) -> None:
        """Fetch this profile's notes as a chat starts.

        Hermes reads SOUL.md after the provider starts, so a new
        soul shows in this chat. It reads the two memory files
        before, so a change to those is kept and shown through the
        provider's own prompt block.
        """
        self._late_notes = {}

        if self._agent_context != "primary":
            return
        if not self._hermes_home:
            return
        if not self.is_available():
            return

        try:
            changed = pull_notes(
                self._client,
                self._profile(),
                self._hermes_home,
                timeout=NOTES_TIMEOUT,
            )
        except (BrainUnreachable, BrainRefused, OSError) as exc:
            logger.warning("lancedb could not refresh the notes: %s", exc)
            return

        if changed:
            logger.info("lancedb refreshed the notes: %s", ", ".join(changed))

        self._late_notes = read_early_notes(self._hermes_home, changed)

    def _profile(self) -> str:
        return self._agent_identity or DEFAULT_PROFILE

    def _context(self, session_id: str = "") -> Dict[str, Any]:
        return {
            "session_id": session_id or self._session_id,
            "platform": self._platform,
            "agent_context": self._agent_context,
            "agent_identity": self._agent_identity,
            "agent_workspace": self._agent_workspace,
            "user_id": self._user_id,
            "message_index": self._message_index,
        }

    def _call(
        self,
        operation: str,
        payload: Dict[str, Any],
        *,
        context: Dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Dict[str, Any]:
        if self._client is None:
            self._client = client_from(self._settings)

        body = dict(payload)
        body["context"] = context or self._context()
        return self._client.call(
            self._profile(),
            operation,
            body,
            timeout=timeout,
        )

    def _quietly(
        self,
        operation: str,
        payload: Dict[str, Any],
        *,
        context: Dict[str, Any] | None = None,
        timeout: float | None = None,
    ) -> Dict[str, Any]:
        """Call the brain from a hook: log a failure, never raise."""
        try:
            return self._call(
                operation,
                payload,
                context=context,
                timeout=timeout,
            )
        except (BrainUnreachable, BrainRefused) as exc:
            logger.warning(
                "lancedb %s did not reach the brain: %s",
                operation,
                exc,
            )
            return {}

    def _should_write(self) -> bool:
        return self._agent_context not in {"cron", "subagent", "flush"}

    def system_prompt_block(self) -> str:
        block = with_body_note(PROMPT_BLOCK, self._hermes_home)
        return with_late_notes(block, self._late_notes)

    def prefetch(self, query: str, *, session_id: str = "") -> str:
        thread = self._prefetch_thread
        if thread and thread.is_alive():
            thread.join(timeout=PREFETCH_JOIN_TIMEOUT)

        with self._prefetch_lock:
            result = self._prefetch_result
            self._prefetch_result = ""

        return result

    def queue_prefetch(self, query: str, *, session_id: str = "") -> None:
        if not query:
            return
        if not self._initialized:
            return

        def _run() -> None:
            reply = self._quietly("prefetch", {"query": query})
            text = str(reply.get("text") or "")
            if not text:
                return

            with self._prefetch_lock:
                self._prefetch_result = text

        self._prefetch_thread = threading.Thread(
            target=_run,
            daemon=True,
            name="lancedb-remote-prefetch",
        )
        self._prefetch_thread.start()

    def sync_turn(
        self,
        user_content: str,
        assistant_content: str,
        *,
        session_id: str = "",
    ) -> None:
        if not self._should_write():
            return

        sid = session_id or self._session_id
        # Take the context, then count the turn, before the call: a
        # turn the brain missed must not hand its index to the next.
        context = self._context(sid)
        self._message_index += ROWS_PER_TURN

        self._quietly(
            "sync-turn",
            {
                "user": user_content,
                "assistant": assistant_content,
                "session_id": sid,
            },
            context=context,
        )

    def get_tool_schemas(self) -> List[Dict[str, Any]]:
        return TOOL_SCHEMAS

    def handle_tool_call(
        self,
        tool_name: str,
        args: Dict[str, Any],
        **kwargs,
    ) -> str:
        try:
            reply = self._call("tool", {"name": tool_name, "args": args or {}})
        except BrainUnreachable as exc:
            return tool_error(f"{exc}. {UNREACHABLE_HINT}")
        except BrainRefused as exc:
            return tool_error(str(exc))

        result = reply.get("result")
        if not isinstance(result, str):
            return tool_error("the brain sent no result for this tool")

        return result

    def on_session_switch(
        self,
        new_session_id: str,
        *,
        parent_session_id: str = "",
        reset: bool = False,
        **kwargs,
    ) -> None:
        self._session_id = new_session_id
        if reset:
            self._message_index = 0
        if kwargs.get("agent_workspace") is not None:
            self._agent_workspace = str(kwargs.get("agent_workspace") or "")
        if kwargs.get("agent_identity") is not None:
            self._agent_identity = str(kwargs.get("agent_identity") or "")
        if kwargs.get("user_id") is not None:
            self._user_id = str(kwargs.get("user_id") or "")

    def on_memory_write(
        self,
        action: str,
        target: str,
        content: str,
        metadata: Dict[str, Any] | None = None,
    ) -> None:
        if action != "add":
            return
        if not content:
            return
        if not self._should_write():
            return

        self._quietly(
            "memory-write",
            {
                "action": action,
                "target": target,
                "content": content,
                "metadata": metadata or {},
            },
        )

    def on_pre_compress(self, messages: List[Dict[str, Any]]) -> str:
        if not self._should_write():
            return ""

        reply = self._quietly(
            "pre-compress",
            {"messages": spoken_messages(messages)},
            timeout=PRE_COMPRESS_TIMEOUT,
        )
        return str(reply.get("text") or "")

    def on_session_end(self, messages: List[Dict[str, Any]]) -> None:
        if not self._should_write():
            return

        self._quietly(
            "session-end",
            {"messages": spoken_messages(messages)},
        )

    def shutdown(self) -> None:
        thread = self._prefetch_thread
        if thread and thread.is_alive():
            thread.join(timeout=PREFETCH_JOIN_TIMEOUT)

        self._initialized = False
        logger.info("lancedb remote provider shutdown")

    def get_config_schema(self) -> List[Dict[str, Any]]:
        """Nothing to ask: the address and the token variable are set
        with ``hermes config set plugins.lancedb.remote.url``."""
        return []
