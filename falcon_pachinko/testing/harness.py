"""pytest harness for simulator-backed WebSocket routing."""

from __future__ import annotations

import asyncio
import dataclasses as dc
import typing as typ
from contextlib import asynccontextmanager, suppress

import falcon.asgi
import msgspec.json as msjson

from falcon_pachinko._testing_harness import (
    _HarnessSimulator,
    _OriginalWebSocket,
    _TestRequest,
)
from falcon_pachinko.router import WebSocketRouter

from ._common import FrameKind, _decode_json

_STARTUP_READY_TIMEOUT = 5

if typ.TYPE_CHECKING:
    import collections.abc as cabc

    from falcon_pachinko.lifecycle import WebSocketSession
    from falcon_pachinko.router import ResourceFactory
    from falcon_pachinko.testing.simulator import WebSocketSimulator


@dc.dataclass(slots=True)
class SimulatorConnection:
    """Describe a simulated connection managed by the pytest harness."""

    path: str
    router: WebSocketRouter
    simulator: WebSocketSimulator
    request: object
    websocket: _OriginalWebSocket
    session: WebSocketSession | None = None
    _json_decoder: msjson.Decoder[object] = dc.field(init=False, repr=False)
    _decoders: dict[type[object], msjson.Decoder[object]] = dc.field(
        init=False, repr=False, default_factory=dict
    )

    def __post_init__(self) -> None:
        """Initialize a decoder used to inspect outbound JSON frames."""
        self._json_decoder = msjson.Decoder()

    @property
    def accepted(self) -> bool:
        """``True`` when the simulator accepted the handshake."""
        return self.simulator.accepted

    @property
    def closed(self) -> bool:
        """``True`` once the simulator recorded connection closure."""
        return self.simulator.closed

    @property
    def close_code(self) -> int | None:
        """Expose the close code recorded by the simulator."""
        return self.simulator.close_code

    @property
    def sent_messages(self) -> list[object]:
        """Snapshot of the frames emitted by the resource."""
        return list(self.simulator.sent_messages)

    @property
    def subprotocol(self) -> str | None:
        """Expose the negotiated subprotocol from the simulator."""
        return self.simulator.subprotocol

    # pylint: disable-next=trivial-attribute-wrapper  # deliberate public facade API: SimulatorConnection hides the simulator's private queues from test authors
    def pop_sent(self) -> object:
        """Pop the next outbound frame without decoding."""
        return self.simulator.pop_sent()

    def pop_sent_json(self, payload_type: type[object] | None = None) -> object:
        """Pop the next outbound frame and decode it as JSON.

        Returns
        -------
        object
            The decoded JSON payload, using ``payload_type`` when supplied.

        Unsupported frames raise ``TypeError`` through the shared decoder.
        """
        raw = self.pop_sent()
        return _decode_json(self._decoder_for(payload_type), raw, payload_type)

    def _decoder_for(self, payload_type: type[object] | None) -> msjson.Decoder:
        """Return a cached decoder for ``payload_type``."""
        if payload_type is None:
            return self._json_decoder
        if (decoder := self._decoders.get(payload_type)) is None:
            decoder = self._decoders[payload_type] = msjson.Decoder(payload_type)
        return decoder

    async def push_json(self, payload: object) -> None:
        """Queue a JSON payload for the resource to consume."""
        await self.simulator.push_json(payload)

    async def push_text(self, message: str) -> None:
        """Queue a UTF-8 text frame for the resource."""
        await self.simulator.push_text(message)

    async def push_bytes(self, payload: bytes | bytearray | memoryview) -> None:
        """Queue a binary frame for the resource."""
        await self.simulator.push_bytes(payload)

    async def wait_for_sent_count(self, count: int) -> None:
        """Wait until the router has processed the requested number of replies."""
        await self.simulator.wait_for_sent_count(count)

    async def disconnect(self, code: int = 1000) -> None:
        """Queue a client disconnect after any pending inbound frames."""
        await self.simulator.push_disconnect(code)


class SimulatorRouterHarness:
    """Manage a simulator-backed router mounted on a Falcon ASGI app."""

    def __init__(
        self,
        *,
        mount: str = "/",
        resource_factory: ResourceFactory | None = None,
    ) -> None:
        """Create a mounted router whose simulated sessions own frame reception."""
        self.app = falcon.asgi.App()
        self._mount_prefix = self._normalize_mount(mount)
        self._pending_simulator: WebSocketSimulator | None = None
        self.router = WebSocketRouter(
            resource_factory=resource_factory,
            simulator_factory=self._provide_simulator,
        )
        self._mounted = False
        self.mount(self._mount_prefix)

    def mount(self, prefix: str) -> None:
        """Mount the router at ``prefix`` and register it with the app."""
        normalized = self._normalize_mount(prefix)
        if self._mounted:
            if normalized != self._mount_prefix:
                msg = f"router already mounted at {self._mount_prefix!r}"
                raise RuntimeError(msg)
            return
        self.router.mount(normalized)
        self.app.add_route(normalized, self.router)
        self._mount_prefix = normalized
        self._mounted = True

    def discard_pending_simulator(self) -> None:
        """Drop any simulator staged for the next connection."""
        self._pending_simulator = None

    @staticmethod
    def _normalize_mount(prefix: str) -> str:
        """Return the prefix with a leading slash and no trailing one, except `/`."""
        if not prefix:
            return "/"
        if not prefix.startswith("/"):
            prefix = f"/{prefix}"
        return prefix.rstrip("/") or "/"

    def _provide_simulator(self, req: object, ws: object) -> WebSocketSimulator:
        """Return the simulator associated with the next connection."""
        simulator = self._pending_simulator or _HarnessSimulator()
        self._pending_simulator = None
        if isinstance(simulator, _HarnessSimulator) and isinstance(
            ws, _OriginalWebSocket
        ):
            simulator.bind_original(ws)
        return simulator

    def _compose_path(self, path: str) -> str:
        """Return ``path`` prefixed with the mount unless it already carries it."""
        if not path:
            return self._mount_prefix
        if not path.startswith("/"):
            path = f"/{path}"
        if path.startswith(self._mount_prefix):
            return path
        return path if self._mount_prefix == "/" else f"{self._mount_prefix}{path}"

    async def _start_connection(
        self,
        path: str,
        *,
        initial_inbound: cabc.Iterable[tuple[object, FrameKind]] | None,
        headers: cabc.Mapping[str, str] | None,
    ) -> _ConnectionSession:
        """Negotiate the connection, start its session, and wait until ready."""
        simulator = _HarnessSimulator()
        self._pending_simulator = simulator
        if initial_inbound is not None:
            for payload, kind in initial_inbound:
                await simulator.push_message(payload, kind=kind)
        request_path = self._compose_path(path)
        request = _TestRequest(
            path=request_path,
            path_template=self._mount_prefix,
            headers={key.lower(): value for key, value in (headers or {}).items()},
        )
        original = _OriginalWebSocket()
        session = _ConnectionSession(request_path, simulator, request, original)
        try:
            session.session = await self.router.negotiate(request, original)
            if session.session is not None:
                session.router_task = asyncio.create_task(session.session.run())
                # Let post-accept setup fail before exposing the fixture handle.
                await asyncio.sleep(0)
            await self._wait_until_ready(simulator, session.router_task)
        except (Exception, asyncio.CancelledError):
            await self._rollback_startup(session)
            raise
        return session

    async def _rollback_startup(self, session: _ConnectionSession) -> None:
        """Clean up a failed setup while preserving its original exception."""
        self._pending_simulator = None
        if session.session is not None:
            with suppress(Exception, asyncio.CancelledError):
                await session.session.ws.close()
            with suppress(Exception, asyncio.CancelledError):
                await session.session.aclose()
        with suppress(Exception, asyncio.CancelledError):
            await session.simulator.close()
        with suppress(Exception, asyncio.CancelledError):
            if not session.websocket.closed:
                await session.websocket.close()
        with suppress(Exception, asyncio.CancelledError):
            if session.router_task is not None:
                await self._await_router_task(session.router_task)

    async def _finish_connection(self, session: _ConnectionSession) -> None:
        """Close test sockets and await the router's accepted-session task."""
        self._pending_simulator = None
        try:
            if session.session is not None:
                await self._close_accepted_session(session)
            elif not session.simulator.closed:
                await session.simulator.close()
            if not session.websocket.closed:
                await session.websocket.close()
        except BaseException:
            await self._rollback_startup(session)
            raise

    async def _close_accepted_session(self, session: _ConnectionSession) -> None:
        """Finalize the accepted handle and retrieve its run-task result."""
        accepted_session = session.session
        if accepted_session is None:
            return
        await accepted_session.ws.close()
        router_task = session.router_task
        cancelled_for_exit = await self._stop_router_task(router_task)
        self._retrieve_task_exception(router_task)
        await self._close_session_handle(
            accepted_session, cancelled_for_exit=cancelled_for_exit
        )

    @staticmethod
    async def _stop_router_task(router_task: asyncio.Task[None] | None) -> bool:
        """Wait briefly for routing to finish, then cancel it for fixture exit."""
        if router_task is None or router_task.done():
            return False
        await asyncio.wait({router_task}, timeout=1.0)
        if router_task.done():
            return False
        router_task.cancel()
        with suppress(Exception, asyncio.CancelledError):
            await router_task
        return True

    @staticmethod
    async def _close_session_handle(
        accepted_session: WebSocketSession, *, cancelled_for_exit: bool
    ) -> None:
        """Finalize the handle without swallowing caller cancellation."""
        try:
            await accepted_session.aclose()
        except asyncio.CancelledError:
            current_task = asyncio.current_task()
            cancellation_is_requested = (
                current_task is not None and current_task.cancelling() > 0
            )
            if not cancelled_for_exit or cancellation_is_requested:
                raise

    @staticmethod
    def _retrieve_task_exception(router_task: asyncio.Task[None] | None) -> None:
        """Retrieve a completed session error not consumed by ``aclose``."""
        if router_task is None:
            return
        if not router_task.done():
            return
        if router_task.cancelled():
            return
        router_task.exception()

    @asynccontextmanager
    async def connect(
        self,
        path: str,
        *,
        initial_inbound: cabc.Iterable[tuple[object, FrameKind]] | None = None,
        headers: cabc.Mapping[str, str] | None = None,
    ) -> cabc.AsyncGenerator[SimulatorConnection, None]:
        """Dispatch ``path`` through the router yielding a connection helper.

        Yields
        ------
        SimulatorConnection
            A helper bound to the simulator serving ``path``. Both the
            simulator and the underlying websocket stub are closed on exit.

        Cancellation during setup or session waiting is propagated after
        cleanup.

        Raises
        ------
        RuntimeError
            If the router has not been mounted yet.
        """
        if not self._mounted:
            msg = "router must be mounted before establishing connections"
            raise RuntimeError(msg)

        session = await self._start_connection(
            path, initial_inbound=initial_inbound, headers=headers
        )

        try:
            yield SimulatorConnection(
                path=session.path,
                router=self.router,
                simulator=session.simulator,
                request=session.request,
                websocket=session.websocket,
                session=session.session,
            )
        finally:
            await self._finish_connection(session)

    @staticmethod
    async def _wait_until_ready(
        simulator: _HarnessSimulator,
        router_task: asyncio.Task[None] | None,
    ) -> None:
        """Wait until routing accepts, closes, or fails before yielding."""
        readiness_task = asyncio.create_task(simulator.ready_event.wait())
        try:
            await SimulatorRouterHarness._wait_for_startup(readiness_task, router_task)
        finally:
            readiness_task.cancel()
            with suppress(asyncio.CancelledError):
                await readiness_task
        await SimulatorRouterHarness._wait_for_closed_router(simulator, router_task)

    @staticmethod
    async def _wait_for_startup(
        readiness_task: asyncio.Task[bool],
        router_task: asyncio.Task[None] | None,
    ) -> None:
        """Wait for readiness or router termination, preserving router errors."""
        waiters: set[asyncio.Future[typ.Any]] = {readiness_task}
        if router_task is not None:
            waiters.add(router_task)
        done, _ = await asyncio.wait(
            waiters,
            timeout=_STARTUP_READY_TIMEOUT,
            return_when=asyncio.FIRST_COMPLETED,
        )
        if not done:
            msg = "router did not accept or reject the simulated connection"
            raise TimeoutError(msg)
        if router_task is None:
            return
        if router_task in done:
            router_task.result()

    @staticmethod
    async def _wait_for_closed_router(
        simulator: _HarnessSimulator,
        router_task: asyncio.Task[None] | None,
    ) -> None:
        """Finish a router task that closed before readiness was signalled."""
        if not simulator.closed:
            return
        if router_task is None:
            return
        if router_task.done():
            router_task.result()
            return
        await asyncio.wait_for(
            asyncio.shield(router_task), timeout=_STARTUP_READY_TIMEOUT
        )

    @staticmethod
    async def _await_router_task(router_task: asyncio.Task[None]) -> None:
        """Await session completion and cancel it if teardown exceeds timeout."""
        try:
            await asyncio.wait_for(asyncio.shield(router_task), timeout=5)
        except TimeoutError as exc:
            router_task.cancel()
            with suppress(asyncio.CancelledError, TimeoutError):
                await asyncio.wait_for(router_task, timeout=5)
            msg = "router session did not stop after the simulator closed"
            raise TimeoutError(msg) from exc


@dc.dataclass(slots=True)
class _ConnectionSession:
    """Resources owned while one simulator-backed router session is active."""

    path: str
    simulator: WebSocketSimulator
    request: object
    websocket: _OriginalWebSocket
    session: WebSocketSession | None = None
    router_task: asyncio.Task[None] | None = None
