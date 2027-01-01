"""Socket and resource doubles for router-owned session lifecycle tests."""

from __future__ import annotations

import asyncio
import collections
import typing as typ

import falcon

from falcon_pachinko import WebSocketLike, WebSocketResource, WebSocketRouter


class SessionSocket(WebSocketLike):
    """Yield real-session-shaped frames, or block until cancellation."""

    def __init__(
        self,
        frames: tuple[object, ...] | None = (),
        *,
        accept_error: Exception | None = None,
    ) -> None:
        """Queue ``frames``, or block receives forever when it is ``None``."""
        self.accepted = False
        self.closed = False
        self.close_codes: list[int] = []
        self.receive_calls = 0
        self.frames = None if frames is None else collections.deque(frames)
        self.accept_error = accept_error
        self.receiving = asyncio.Event()

    @property
    def close_code(self) -> int | None:
        """Expose the transport's first close code like Falcon's socket."""
        return self.close_codes[0] if self.close_codes else None

    @property
    def unaccepted(self) -> bool:
        """Expose Falcon's public handshake state to the session driver."""
        return not self.accepted

    async def accept(
        self,
        subprotocol: str | None = None,
        headers: object = None,
    ) -> None:
        """Accept unless the configured handshake failure is raised."""
        if self.accept_error is not None:
            raise self.accept_error
        self.accepted = True

    async def close(self, code: int | None = 1000, reason: str | None = None) -> None:
        """Record session closure."""
        self.closed = True
        self.close_codes.append(1000 if code is None else code)

    async def send_media(self, data: object) -> None:
        """Reject sends; these router tests record dispatch directly."""
        raise NotImplementedError

    async def send_text(self, message: str) -> None:
        """Reject text sends; these router tests record dispatch directly."""
        raise NotImplementedError

    async def receive_text(self) -> str:
        """Reject text receives; these router tests feed decoded frames."""
        raise NotImplementedError

    async def receive_media(self) -> object:
        """Yield queued frames then a peer disconnect with code 4000."""
        self.receive_calls += 1
        self.receiving.set()
        if self.frames is None:
            await asyncio.Event().wait()
        if self.frames:
            return self.frames.popleft()
        raise falcon.WebSocketDisconnected(4000)


class SessionResource(WebSocketResource):
    """Record session dispatch and exactly-once disconnect cleanup."""

    def __init__(self, *, dispatch_error: Exception | None = None) -> None:
        """Start empty frame and disconnect logs, optionally failing dispatch."""
        self.frames: list[str | bytes] = []
        self.disconnects: list[tuple[object, int]] = []
        self.dispatch_error = dispatch_error
        self.websocket: object | None = None

    @typ.override
    async def on_connect(self, req: object, ws: object, **params: object) -> bool:
        """Accept the connection."""
        self.websocket = ws
        return True

    @typ.override
    async def dispatch(self, ws: object, raw: str | bytes) -> None:
        """Record frames in order, unless dispatch is configured to fail."""
        self.frames.append(raw)
        if self.dispatch_error is not None:
            raise self.dispatch_error

    @typ.override
    async def on_disconnect(self, ws: object, close_code: int) -> None:
        """Record each cleanup invocation and observed close code."""
        self.disconnects.append((ws, close_code))


def session_router(
    resource: SessionResource, *, receive_loop: bool = True
) -> WebSocketRouter:
    """Mount a single resource for router-owned session lifecycle tests."""
    router = WebSocketRouter(receive_loop=receive_loop)
    router.add_route("/session", lambda: resource)
    router.mount("/")
    return router
