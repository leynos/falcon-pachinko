"""In-memory WebSocket simulators for hermetic testing."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ
from contextlib import asynccontextmanager

import falcon
import msgspec.json as msjson

from ._common import (
    _BINARY_PAYLOAD_REQUIRED_MSG,
    _EXPECTED_BYTES_MSG,
    _EXPECTED_TEXT_MSG,
    _TEXT_PAYLOAD_REQUIRED_MSG,
    _UNSUPPORTED_FRAME_KIND_MSG,
    DisconnectSentinel,
    FrameKind,
    _decode_json,
    _LifecycleSocket,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


@dc.dataclass(frozen=True, slots=True)
class _DisconnectMarker:
    """Queue an explicit peer disconnect with its close code."""

    code: int


class WebSocketSimulator(_LifecycleSocket):
    """In-memory :class:`WebSocketLike` implementation for hermetic tests.

    Its public frame-count waiter keeps harnesses from reaching into the
    simulator's private event state.
    """

    def __init__(
        self,
        *,
        inbound: asyncio.Queue[object] | None = None,
        outbound: asyncio.Queue[object] | None = None,
    ) -> None:
        """Create a simulator with optional queues for each frame direction.

        Parameters
        ----------
        inbound : asyncio.Queue or None
            Queue of frames received by the simulated application.
        outbound : asyncio.Queue or None
            Queue of frames sent by the simulated application.
        """
        super().__init__()
        self._inbound = inbound or asyncio.Queue()
        self._outbound = outbound or asyncio.Queue()
        self._json_encoder = msjson.Encoder()
        self._default_decoder = msjson.Decoder()
        self._decoders: dict[type[object], msjson.Decoder] = {}
        self.sent_messages: list[object] = []
        self.received_messages: list[object] = []
        self._outbound_event = asyncio.Event()

    # pylint: disable-next=trivial-attribute-wrapper  # deliberate public API: the inbound queue is private, so callers need this accessor to inspect backlog depth
    def pending_inbound(self) -> int:
        """Return the number of queued inbound frames."""
        return self._inbound.qsize()

    def _decoder_for(self, payload_type: type[object] | None) -> msjson.Decoder:
        """Return a cached decoder for ``payload_type``."""
        if payload_type is None:
            return self._default_decoder
        if (decoder := self._decoders.get(payload_type)) is None:
            decoder = self._decoders[payload_type] = msjson.Decoder(payload_type)
        return decoder

    async def send_media(
        self, data: object, payload_type: object | None = None
    ) -> None:
        """Record ``data`` as an outbound frame."""
        del payload_type
        await self._outbound.put(data)
        self.sent_messages.append(data)
        self._outbound_event.set()

    async def close(self, code: int | None = 1000, reason: str | None = None) -> None:
        """Close the socket and wake any pending receive operation."""
        if self.closed:
            return
        await super().close(code, reason)
        # Keep queued inbound frames ahead of the disconnect notification. If
        # the queue is full, the closed-and-empty path reports the close later.
        close_code = self.close_code
        if close_code is None:
            close_code = code
        if close_code is None:
            close_code = 1000
        if not self._inbound.full():
            self._inbound.put_nowait(DisconnectSentinel(close_code))

    async def receive_media(self) -> object:
        """Return the next inbound frame queued via :meth:`push_message`."""
        if self.closed and self._inbound.empty():
            raise falcon.WebSocketDisconnected(self.close_code)
        message = await self._inbound.get()
        match message:
            case DisconnectSentinel(code=code):
                # Separate router and harness readers may be waiting together.
                if not self._inbound.full():
                    self._inbound.put_nowait(message)
                raise falcon.WebSocketDisconnected(code)
            case _DisconnectMarker(code=code):
                await self.close(code=code)
                effective_code = (
                    self.close_code if self.close_code is not None else code
                )
                raise falcon.WebSocketDisconnected(effective_code)
            case _:
                self.received_messages.append(message)
                return message

    async def next_sent(self) -> object:
        """Await the next outbound frame emitted by the simulator."""
        return await self._outbound.get()

    async def wait_for_sent_count(self, count: int) -> None:
        """Wait until at least ``count`` outbound frames have been processed."""
        while len(self.sent_messages) < count:
            self._outbound_event.clear()
            if len(self.sent_messages) >= count:
                return
            await self._outbound_event.wait()

    def pop_sent(self) -> object:
        """Pop the next outbound frame synchronously."""
        try:
            return self._outbound.get_nowait()
        except asyncio.QueueEmpty as exc:
            msg = "No sent messages available"
            raise LookupError(msg) from exc

    async def send_text(self, message: str) -> None:
        """Send a UTF-8 text frame."""
        if not isinstance(message, str):
            raise TypeError(_TEXT_PAYLOAD_REQUIRED_MSG)
        await self.send_media(message)

    async def send_bytes(self, payload: bytes | bytearray | memoryview) -> None:
        """Send a binary frame."""
        if not isinstance(payload, bytes | bytearray | memoryview):
            raise TypeError(_BINARY_PAYLOAD_REQUIRED_MSG)
        await self.send_media(bytes(payload))

    async def send_json(self, payload: object) -> None:
        """Encode ``payload`` as JSON and send it as bytes."""
        await self.send_media(self._json_encoder.encode(payload))

    async def receive_text(self) -> str:
        """Receive the next frame ensuring it is textual."""
        message = await self.receive_media()
        if not isinstance(message, str):
            raise TypeError(_EXPECTED_TEXT_MSG)
        return message

    async def receive_bytes(self) -> bytes:
        """Receive the next frame ensuring it is binary."""
        message = await self.receive_media()
        if isinstance(message, bytes):
            return message
        raise TypeError(_EXPECTED_BYTES_MSG)

    async def receive_json(self, payload_type: type[object] | None = None) -> object:
        """Receive and decode a JSON payload.

        Returns
        -------
        object
            The decoded payload, using ``payload_type`` when supplied.

        Unsupported frames raise ``TypeError`` through the shared decoder.
        """
        message = await self.receive_media()
        return _decode_json(self._decoder_for(payload_type), message, payload_type)

    async def push_message(self, payload: object, *, kind: FrameKind = "json") -> None:
        """Queue ``payload`` as if it were received from the peer."""
        if self.closed:
            raise falcon.WebSocketDisconnected(self.close_code)
        data = self._prepare_inbound_payload(payload, kind)
        await self._inbound.put(data)

    async def push_disconnect(self, code: int = 1000) -> None:
        """Queue a peer disconnect after any frames already in the queue."""
        if self.closed:
            raise falcon.WebSocketDisconnected(self.close_code)
        await self._inbound.put(_DisconnectMarker(code))

    def _prepare_inbound_payload(self, payload: object, kind: FrameKind) -> object:
        """Convert ``payload`` to the frame form for ``kind``, validating its type."""
        match kind:
            case "text":
                return self._prepare_text_payload(payload)
            case "bytes":
                return self._prepare_bytes_payload(payload)
            case "json":
                return self._json_encoder.encode(payload)
            case _:  # pragma: no cover - safeguarded by FrameKind literal
                raise ValueError(_UNSUPPORTED_FRAME_KIND_MSG.format(frame_kind=kind))

    @staticmethod
    def _prepare_text_payload(payload: object) -> str:
        """Return ``payload`` unchanged after checking that it is a ``str``."""
        if not isinstance(payload, str):
            raise TypeError(_TEXT_PAYLOAD_REQUIRED_MSG)
        return payload

    @staticmethod
    def _prepare_bytes_payload(payload: object) -> bytes:
        """Return ``payload`` as immutable bytes after checking it is bytes-like."""
        if not isinstance(payload, bytes | bytearray | memoryview):
            raise TypeError(_BINARY_PAYLOAD_REQUIRED_MSG)
        return bytes(payload)

    async def push_text(self, message: str) -> None:
        """Queue a UTF-8 text frame."""
        await self.push_message(message, kind="text")

    async def push_bytes(self, payload: bytes | bytearray | memoryview) -> None:
        """Queue a binary frame."""
        await self.push_message(payload, kind="bytes")

    async def push_json(self, payload: object) -> None:
        """Queue a JSON payload."""
        await self.push_message(payload, kind="json")

    @asynccontextmanager
    async def connected(
        self, *, subprotocol: str | None = None
    ) -> cabc.AsyncGenerator[WebSocketSimulator, None]:
        """Accept the connection on entry and close it on exit."""
        await self.accept(subprotocol=subprotocol)
        try:
            yield self
        finally:
            if not self._closed:
                await self.close()
