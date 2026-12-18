"""HTTP client a remote body uses to reach the brain.

Standard library only. A body in remote mode holds no table and no
embedder, so it must not need the packages that open one.
"""
from __future__ import annotations

import json
import socket
import urllib.error
import urllib.request
from typing import Any, Dict
from urllib.parse import quote

API_PREFIX = "/v1"

USER_AGENT = "hermes-agent-memory"


class BrainUnreachable(RuntimeError):
    """Raised when the brain cannot be reached or does not answer."""


class BrainRefused(RuntimeError):
    """Raised when the brain answers with an error of its own."""


def _error_text(body: bytes) -> str:
    try:
        payload = json.loads(body.decode("utf-8"))
    except Exception:
        return body.decode("utf-8", "replace")[:200]

    if isinstance(payload, dict):
        return str(payload.get("error") or payload)[:200]

    return str(payload)[:200]


class BrainClient:
    """Calls one brain. Holds a URL and a token, and nothing else."""

    def __init__(
        self,
        url: str,
        token: str,
        *,
        timeout: float,
    ) -> None:
        self.url = (url or "").rstrip("/")
        self._token = token or ""
        self.timeout = float(timeout)

    def _request(
        self,
        method: str,
        path: str,
        payload: Dict[str, Any] | None,
        timeout: float | None,
    ) -> Dict[str, Any]:
        if not self.url:
            raise BrainUnreachable("no brain URL is configured")

        data = None
        headers = {
            "Accept": "application/json",
            "User-Agent": USER_AGENT,
        }
        if self._token:
            headers["Authorization"] = f"Bearer {self._token}"
        if payload is not None:
            data = json.dumps(payload, default=str).encode("utf-8")
            headers["Content-Type"] = "application/json"

        request = urllib.request.Request(
            self.url + API_PREFIX + path,
            data=data,
            headers=headers,
            method=method,
        )

        try:
            with urllib.request.urlopen(
                request,
                timeout=timeout or self.timeout,
            ) as response:
                body = response.read()
        except urllib.error.HTTPError as exc:
            detail = _error_text(exc.read())
            if exc.code in (502, 503, 504):
                raise BrainUnreachable(
                    f"the brain at {self.url} is down ({exc.code})"
                ) from exc
            raise BrainRefused(
                f"the brain answered {exc.code}: {detail}"
            ) from exc
        except (urllib.error.URLError, socket.timeout, OSError) as exc:
            reason = getattr(exc, "reason", exc)
            raise BrainUnreachable(
                f"the brain at {self.url} did not answer: {reason}"
            ) from exc

        try:
            return json.loads(body.decode("utf-8"))
        except Exception as exc:
            raise BrainRefused(
                "the brain sent a reply that is not JSON"
            ) from exc

    def get(
        self,
        path: str,
        *,
        timeout: float | None = None,
    ) -> Dict[str, Any]:
        return self._request("GET", path, None, timeout)

    def call(
        self,
        profile: str,
        operation: str,
        payload: Dict[str, Any],
        *,
        timeout: float | None = None,
    ) -> Dict[str, Any]:
        """Run *operation* on *profile*'s memory and return the reply."""
        path = f"/p/{quote(profile, safe='')}/{operation}"
        return self._request("POST", path, payload, timeout)
