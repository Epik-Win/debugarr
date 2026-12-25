"""Optional outgoing webhook: tells another service when a bug or an issue changes."""
from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
from typing import Any, Dict, Optional

from . import __version__
from .util import utcnow_iso

RETRY_DELAYS = (2, 15)      # seconds before the second and third try


def sign(secret: str, body: bytes) -> str:
    """The X-Debugarr-Signature of a body: an HMAC-SHA256 with the shared secret."""
    return "sha256=" + hmac.new(secret.encode(), body, hashlib.sha256).hexdigest()


class EventSender:
    """Posts each event as JSON to EVENT_WEBHOOK_URL, signed when
    EVENT_WEBHOOK_SECRET is set. Sending never holds up the bot: a receiver
    that stays down after three tries misses the event."""

    def __init__(self, url: str = "", secret: str = "", timeout: int = 10) -> None:
        if url and not url.lower().startswith(("http://", "https://")):
            raise ValueError("EVENT_WEBHOOK_URL must start with http:// or https://")
        self.url, self.secret, self.timeout = url, secret, timeout

    @property
    def enabled(self) -> bool:
        return bool(self.url)

    def emit(self, event: str, data: Dict[str, Any]) -> Optional["asyncio.Task[None]"]:
        if not self.enabled:
            return None
        body = json.dumps({"event": event, "at": utcnow_iso(), "version": __version__, "data": data},
                          ensure_ascii=False).encode()
        return asyncio.create_task(self._send(event, body))

    async def _send(self, event: str, body: bytes) -> None:
        import aiohttp

        headers = {"Content-Type": "application/json", "X-Debugarr-Event": event}
        if self.secret:
            headers["X-Debugarr-Signature"] = sign(self.secret, body)
        problem = ""
        for delay in (0, *RETRY_DELAYS):
            if delay:
                await asyncio.sleep(delay)
            try:
                async with aiohttp.ClientSession(timeout=aiohttp.ClientTimeout(total=self.timeout)) as session:
                    async with session.post(self.url, data=body, headers=headers, allow_redirects=False) as response:
                        if response.status < 300:
                            return
                        problem = f"HTTP {response.status}"
            except Exception as exc:
                problem = type(exc).__name__
        print(f"Event webhook: {event} was not delivered ({problem})")
