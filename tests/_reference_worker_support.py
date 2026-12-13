"""Shared doubles and helpers for the reference announcement worker tests."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import typing as typ

from examples.reference_app.resources import _workspace_room
from examples.reference_app.workers import announcement_worker
from tests._stubs import RecordingWebSocket, SignallingWebSocket

if typ.TYPE_CHECKING:
    import pytest

    from examples.reference_app.services import Announcement, AnnouncementFeed
    from falcon_pachinko.protocols import WebSocketLike
    from falcon_pachinko.websocket import WebSocketConnectionManager
    from falcon_pachinko.workers import WorkerController

EVENT_WAIT_TIMEOUT = 2.0
RESTART_DELAY = 0.25
SEND_TIMEOUT = 0.05
DEADLINE_UPPER_BOUND = 0.9
WORKER_LOGGER = "examples.reference_app.workers"


class ScriptedClock:
    """Controllable monotonic clock for exact latency assertions."""

    def __init__(self, now: float = 0.0) -> None:
        """Initialise the clock at ``now``."""
        self.now = now

    # pylint: disable-next=trivial-attribute-wrapper  # returning the scripted time is this stub's entire purpose
    def __call__(self) -> float:
        """Return the scripted time."""
        return self.now


class ClockAdvancingSignallingWebSocket(SignallingWebSocket):
    """Recipient that advances the scripted clock after a successful send."""

    def __init__(
        self,
        clock: ScriptedClock,
        delta: float,
        *,
        expected: int,
        received: asyncio.Event,
    ) -> None:
        """Keep the clock delta alongside the signalling configuration."""
        super().__init__(expected=expected, received=received)
        self._clock = clock
        self._delta = delta

    @typ.override
    async def send_media(self, data: object) -> None:
        """Record and signal the send, then advance the scripted clock."""
        await super().send_media(data)
        self._clock.now += self._delta


class ClockAdvancingBlockingWebSocket(RecordingWebSocket):
    """Recipient that advances the scripted clock, then blocks until cancelled."""

    def __init__(self, clock: ScriptedClock, delta: float) -> None:
        """Keep the clock delta for the blocked send."""
        super().__init__()
        self._clock = clock
        self._delta = delta

    @typ.override
    async def send_media(self, data: object) -> None:
        """Advance the clock, then wait for the send deadline to cancel."""
        del data
        self._clock.now += self._delta
        await asyncio.Event().wait()


class BarrierRecordingWebSocket(RecordingWebSocket):
    """Recipient that signals when blocked and waits for a test release."""

    def __init__(self) -> None:
        """Create the blocked and released barrier events."""
        super().__init__()
        self.blocked = asyncio.Event()
        self.released = asyncio.Event()

    @typ.override
    async def send_media(self, data: object) -> None:
        """Signal the blocked send, then wait for the test to release it."""
        self.blocked.set()
        await self.released.wait()
        await super().send_media(data)


class FailingClock:
    """Clock whose post-delivery reads raise."""

    def __init__(self) -> None:
        """Initialise the clock at zero with failures disabled."""
        self.now = 0.0
        self.fail = False

    def __call__(self) -> float:
        """Return the scripted time, or fail once failures are enabled."""
        if self.fail:
            msg = "clock failed"
            raise RuntimeError(msg)
        return self.now


class ObserverAbort(BaseException):
    """BaseException raised by the aborting observer."""


class AbortingObserver:
    """Observer whose restart hook raises a BaseException."""

    @staticmethod
    def span(operation: str) -> contextlib.AbstractContextManager[None]:
        """Return a no-op span."""
        del operation
        return contextlib.nullcontext()

    @staticmethod
    def record_delivery_failure(outcome: str, count: int) -> None:
        """Discard a delivery-failure count."""
        del outcome, count

    @staticmethod
    def record_dropped_event() -> None:
        """Discard a dropped-event count."""

    @staticmethod
    def record_restart() -> None:
        """Raise a BaseException to prove that it propagates."""
        raise ObserverAbort

    @staticmethod
    def record_queue_to_delivery(seconds: float) -> None:
        """Discard an enqueue-to-delivery duration."""
        del seconds


class PublishFailingClock:
    """Clock that fails on publish reads but serves the post-delivery read."""

    def __init__(self) -> None:
        """Initialise the clock with publication failures enabled."""
        self.now = 0.0
        self.publish_fails = True

    def __call__(self) -> float:
        """Fail while publishing, then return the scripted time."""
        if self.publish_fails:
            msg = "publish clock failed"
            raise RuntimeError(msg)
        return self.now


class FailingFeed:
    """Feed double whose first read fails and whose later read blocks."""

    def __init__(self) -> None:
        """Initialise the call count and the blocking-read signal."""
        self.calls = 0
        self.waiting = asyncio.Event()

    async def next_event(self) -> Announcement:
        """Fail once, then block until the worker is cancelled."""
        self.calls += 1
        if self.calls == 1:
            msg = "feed unavailable"
            raise RuntimeError(msg)
        self.waiting.set()
        await asyncio.Event().wait()
        msg = "the failing feed blocks after its first failure"
        raise AssertionError(msg)  # pragma: no cover - unreachable by design


class RecordingSleep:
    """Stand-in for ``asyncio.sleep`` that records the requested delays."""

    def __init__(self) -> None:
        """Initialise the recorder with no delays observed yet."""
        self.delays: list[float] = []

    # pylint: disable-next=trivial-attribute-wrapper  # recording the delay is this stub's entire purpose
    async def __call__(self, delay: float) -> None:
        """Record ``delay`` and return without waiting."""
        self.delays.append(delay)


class _RecordingSpan:
    """Context manager that records the arguments passed to ``__exit__``."""

    def __init__(self, exits: list[tuple[object, object, object]]) -> None:
        """Keep the list that receives each exit argument tuple."""
        self._exits = exits

    def __enter__(self) -> None:
        """Enter the span."""

    def __exit__(
        self,
        exc_type: object,
        exc: object,
        traceback: object,
    ) -> None:
        """Record the exit arguments."""
        self._exits.append((exc_type, exc, traceback))


class RecordingObserver:
    """Observer double that records spans and bounded counters."""

    def __init__(self) -> None:
        """Initialise empty observation logs."""
        self.spans: list[str] = []
        self.failures: list[tuple[str, int]] = []
        self.exits: list[tuple[object, object, object]] = []
        self.latencies: list[float] = []
        self.dropped = 0
        self.restarts = 0

    def span(self, operation: str) -> contextlib.AbstractContextManager[None]:
        """Record the span operation and return a recording context."""
        self.spans.append(operation)
        return _RecordingSpan(self.exits)

    def record_delivery_failure(self, outcome: str, count: int) -> None:
        """Record one bounded delivery-failure observation."""
        self.failures.append((outcome, count))

    def record_dropped_event(self) -> None:
        """Record one dropped announcement."""
        self.dropped += 1

    def record_restart(self) -> None:
        """Record one restart of the consuming loop."""
        self.restarts += 1

    # pylint: disable-next=trivial-attribute-wrapper  # recording the duration is this stub's entire purpose
    def record_queue_to_delivery(self, seconds: float) -> None:
        """Record one enqueue-to-delivery duration."""
        self.latencies.append(seconds)


class FailingObserver:
    """Observer double whose every hook raises."""

    @staticmethod
    def span(operation: str) -> contextlib.AbstractContextManager[None]:
        """Fail while starting a span."""
        del operation
        msg = "observer span failed"
        raise RuntimeError(msg)

    @staticmethod
    def record_delivery_failure(outcome: str, count: int) -> None:
        """Fail while recording a delivery failure."""
        del outcome, count
        msg = "observer metric failed"
        raise RuntimeError(msg)

    @staticmethod
    def record_dropped_event() -> None:
        """Fail while recording a dropped announcement."""
        msg = "observer metric failed"
        raise RuntimeError(msg)

    @staticmethod
    def record_restart() -> None:
        """Fail while recording a restart."""
        msg = "observer metric failed"
        raise RuntimeError(msg)

    @staticmethod
    def record_queue_to_delivery(seconds: float) -> None:
        """Fail while recording an enqueue-to-delivery duration."""
        del seconds
        msg = "observer metric failed"
        raise RuntimeError(msg)


async def register(
    conn_mgr: WebSocketConnectionManager,
    conn_id: str,
    websocket: WebSocketLike,
    workspace_id: str,
) -> None:
    """Join ``conn_id`` to the room announcements for ``workspace_id`` use."""
    await conn_mgr.add_connection(conn_id, websocket)
    await conn_mgr.join_room(conn_id, _workspace_room(workspace_id))


async def wait_for_event(event: asyncio.Event, description: str) -> None:
    """Wait for an event-gated assertion within the test timeout."""
    try:
        await asyncio.wait_for(event.wait(), timeout=EVENT_WAIT_TIMEOUT)
    except TimeoutError as exc:  # pragma: no cover - diagnostic only
        msg = f"timed out waiting for {description}"
        raise AssertionError(msg) from exc


async def start_worker(
    controller: WorkerController,
    conn_mgr: WebSocketConnectionManager,
    feed: AnnouncementFeed,
    **context: object,
) -> asyncio.Task[None]:
    """Start the worker through the controller and return its task."""
    existing = asyncio.all_tasks()
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        **context,
    )
    (task,) = asyncio.all_tasks() - existing
    return task


def error_records(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """Return the captured records logged at error level or above."""
    return [record for record in caplog.records if record.levelno >= logging.ERROR]


def debug_messages(caplog: pytest.LogCaptureFixture) -> list[str]:
    """Return the worker's captured DEBUG messages, interpolated."""
    return [
        record.getMessage()
        for record in caplog.records
        if record.levelno == logging.DEBUG and record.name == WORKER_LOGGER
    ]
