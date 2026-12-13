"""Shared test doubles used by the unit and behaviour suites."""

from __future__ import annotations

import asyncio
import types
import typing as typ
from collections import deque

import falcon

from falcon_pachinko.websocket import (
    ConnectionBackend,
    WebSocketConnectionNotFoundError,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from falcon_pachinko.protocols import WebSocketLike


class RecordingWebSocket:
    """WebSocket stub that records lifecycle changes and sent payloads."""

    def __init__(self, *frames: object) -> None:
        """Create an unaccepted stub that replays the given inbound frames."""
        self.unaccepted = True
        self.accepted = False
        self.closed = False
        self.close_code: int | None = None
        self.lifecycle_event = asyncio.Event()
        self.messages: list[object] = []
        self.receive_calls = 0
        self._frames = deque(frames)

    async def accept(
        self, subprotocol: str | None = None, headers: object = None
    ) -> None:
        """Record that the handshake was accepted."""
        del subprotocol, headers
        if self.closed or self.accepted:
            return
        self.accepted = True
        self.unaccepted = False
        self.lifecycle_event.set()

    # pylint: disable-next=trivial-attribute-wrapper  # protocol stub: WebSocketLike fixes send_media's shape and recording the payload is this stub's entire purpose
    async def send_media(self, data: object) -> None:
        """Record data sent through the stub."""
        self.messages.append(data)

    async def close(self, code: int | None = 1000, reason: str | None = None) -> None:
        """Record closure metadata."""
        del reason
        if self.closed:
            return
        self.closed = True
        self.close_code = 1000 if code is None else code
        self.lifecycle_event.set()

    async def send_text(self, message: str) -> None:
        """Record one text frame through the shared media path."""
        await self.send_media(message)

    async def receive_media(self) -> object:
        """End setup-only router tests with a normal peer disconnect."""
        self.receive_calls += 1
        if self.closed:
            raise falcon.WebSocketDisconnected(self.close_code)
        if self._frames:
            frame = self._frames.popleft()
            if isinstance(frame, BaseException):
                raise frame
            return frame
        raise falcon.WebSocketDisconnected(1000)

    async def receive_text(self) -> str:
        """Receive one frame and require it to be text."""
        message = await self.receive_media()
        if not isinstance(message, str):
            msg = "expected a text WebSocket frame"
            raise TypeError(msg)
        return message


class DisconnectingWebSocket(RecordingWebSocket):
    """WebSocket stub whose recipient has already dropped the connection."""

    def __init__(self, close_code: int = 1001) -> None:
        """Initialise the stub with the close code a dropped peer reports."""
        super().__init__()
        self.close_code = close_code
        self.attempts = 0

    @typ.override
    async def send_media(self, data: object) -> None:
        """Count the attempt, then fail the way an abandoned recipient does."""
        del data
        self.attempts += 1
        raise falcon.WebSocketDisconnected(code=self.close_code)


class SignallingWebSocket(RecordingWebSocket):
    """WebSocket stub that signals after receiving an expected message count."""

    def __init__(self, *, expected: int, received: asyncio.Event) -> None:
        """Initialise the stub with the message count that signals ``received``."""
        super().__init__()
        self._expected = expected
        self._received = received

    @typ.override
    async def send_media(self, data: object) -> None:
        """Record data and signal once the expected count is reached."""
        await super().send_media(data)
        if len(self.messages) >= self._expected:
            self._received.set()


class FailingOnceWebSocket(RecordingWebSocket):
    """WebSocket stub that fails its first send, then records later ones."""

    def __init__(self) -> None:
        """Initialise the stub with no send attempts recorded yet."""
        super().__init__()
        self.sends_attempted = 0

    @typ.override
    async def send_media(self, data: object) -> None:
        """Raise on the first attempt and record subsequent data."""
        self.sends_attempted += 1
        if self.sends_attempted == 1:
            msg = "recipient send failed"
            raise RuntimeError(msg)
        await super().send_media(data)


class AlwaysFailingWebSocket(RecordingWebSocket):
    """WebSocket stub that fails every send, not only the first."""

    @typ.override
    async def send_media(self, data: object) -> None:
        """Raise on every attempt to simulate a persistently failing recipient."""
        del data
        msg = "recipient send failed"
        raise RuntimeError(msg)


class GroupFailingWebSocket(RecordingWebSocket):
    """WebSocket stub that raises one ExceptionGroup of caller-supplied leaves."""

    def __init__(self, *leaves: Exception) -> None:
        """Initialise the stub with the leaves its send failure reports."""
        super().__init__()
        self._leaves = leaves

    @typ.override
    async def send_media(self, data: object) -> None:
        """Raise one ExceptionGroup containing the configured leaves."""
        del data
        msg = "recipient group failure"
        raise ExceptionGroup(msg, list(self._leaves))


class BlockingWebSocket(RecordingWebSocket):
    """WebSocket stub that blocks inside ``send_media`` until cancelled."""

    def __init__(self, *, started: asyncio.Event) -> None:
        """Initialise the stub with the event that signals an in-flight send."""
        super().__init__()
        self._started = started
        self.cancelled = asyncio.Event()

    @typ.override
    async def send_media(self, data: object) -> None:
        """Signal that the send is in flight, then wait for cancellation."""
        self._started.set()
        try:
            await asyncio.Event().wait()
        finally:
            # Reaching this point proves the send was cancelled by a deadline
            # or by shutdown rather than completing.
            self.cancelled.set()


class RequestStub:
    """Minimal request double exposing headers and routing metadata."""

    def __init__(self, path: str, headers: dict[str, str]) -> None:
        """Store the request path and a case-insensitive copy of the headers."""
        self.path = path
        self.path_template = "/ws"
        self._headers = {key.lower(): value for key, value in headers.items()}

    def get_header(self, name: str, default: str | None = None) -> str | None:
        """Return the recorded header value for ``name`` if present."""
        return self._headers.get(name.lower(), default)


class RecordingBackend(ConnectionBackend):
    """Custom backend that records calls for assertion."""

    def __init__(self) -> None:
        """Create empty connection and room registries with an empty call log."""
        self._websockets: dict[str, WebSocketLike] = {}
        self._rooms: dict[str, set[str]] = {}
        self.calls: list[str] = []

    @property
    def websockets(self) -> cabc.Mapping[str, WebSocketLike]:
        """Expose a read-only snapshot of active websockets."""
        return types.MappingProxyType(self._websockets.copy())

    @property
    def rooms(self) -> cabc.Mapping[str, cabc.Collection[str]]:
        """Expose a read-only snapshot of room memberships."""
        snapshot = {room: set(ids) for room, ids in self._rooms.items()}
        return types.MappingProxyType(snapshot)

    async def add_connection(self, conn_id: str, ws: WebSocketLike) -> None:
        """Record a connection registration."""
        self.calls.append(f"add_connection:{conn_id}")
        if conn_id in self._websockets:
            msg = f"Duplicate connection ID: {conn_id!r}"
            raise ValueError(msg)
        self._websockets[conn_id] = ws

    async def remove_connection(self, conn_id: str) -> None:
        """Forget a connection and purge empty rooms."""
        self.calls.append(f"remove_connection:{conn_id}")
        self._websockets.pop(conn_id, None)
        for members in self._rooms.values():
            members.discard(conn_id)
        self._rooms = {room: ids for room, ids in self._rooms.items() if ids}

    async def join_room(self, conn_id: str, room: str) -> None:
        """Associate a connection with a room."""
        self.calls.append(f"join_room:{conn_id}:{room}")
        if conn_id not in self._websockets:
            raise WebSocketConnectionNotFoundError(conn_id)
        self._rooms.setdefault(room, set()).add(conn_id)

    async def leave_room(self, conn_id: str, room: str) -> None:
        """Remove a connection from ``room`` if present."""
        self.calls.append(f"leave_room:{conn_id}:{room}")
        members = self._rooms.get(room)
        if members is None:
            return
        members.discard(conn_id)
        if not members:
            self._rooms.pop(room, None)

    async def get_websocket(self, conn_id: str) -> WebSocketLike | None:
        """Return the websocket for ``conn_id`` when known."""
        self.calls.append(f"get_websocket:{conn_id}")
        return self._websockets.get(conn_id)

    async def snapshot(
        self, room: str | None = None
    ) -> list[tuple[str, WebSocketLike]]:
        """Return a snapshot of members for a room or all connections."""
        label = room if room is not None else "*"
        self.calls.append(f"snapshot:{label}")
        if room is None:
            return list(self._websockets.items())
        members = self._rooms.get(room, set())
        return [
            (cid, self._websockets[cid]) for cid in members if cid in self._websockets
        ]


class SnapshotTimeoutBackend(RecordingBackend):
    """Backend whose room snapshot fails once the way a slow backend would."""

    def __init__(self) -> None:
        """Initialise the backend with its injected failure still pending."""
        super().__init__()
        self.snapshot_failures = 1
        self.snapshot_calls = 0

    @typ.override
    async def snapshot(
        self, room: str | None = None
    ) -> list[tuple[str, WebSocketLike]]:
        """Raise ``TimeoutError`` once, then delegate to the recording backend."""
        self.snapshot_calls += 1
        if self.snapshot_failures:
            self.snapshot_failures -= 1
            raise TimeoutError
        return await super().snapshot(room)


class Hostile:
    """Catch accidental reflection of caller-controlled objects."""

    def __repr__(self) -> str:
        """Reject representation calls."""
        msg = "repr invoked"
        raise AssertionError(msg)

    def __str__(self) -> str:
        """Reject string conversion calls."""
        msg = "str invoked"
        raise AssertionError(msg)

    def __len__(self) -> int:
        """Reject length calls."""
        msg = "len invoked"
        raise AssertionError(msg)
