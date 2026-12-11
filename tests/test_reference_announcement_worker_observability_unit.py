"""Observer-boundary tests for the reference announcement worker."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import typing as typ

import falcon
import pytest
import pytest_asyncio

from examples.reference_app.observability import (
    CONSUME_SPAN,
    DELIVER_SPAN,
    OUTCOME_DISCONNECTED,
    OUTCOME_TIMEOUT,
)
from examples.reference_app.services import Announcement, AnnouncementFeed
from examples.reference_app.workers import announcement_worker
from falcon_pachinko.websocket import WebSocketConnectionManager
from falcon_pachinko.workers import WorkerController
from tests._reference_worker_support import (
    EVENT_WAIT_TIMEOUT,
    RESTART_DELAY,
    SEND_TIMEOUT,
    WORKER_LOGGER,
    FailingObserver,
    RecordingObserver,
    RecordingSleep,
    ScriptedClock,
    debug_messages,
    error_records,
    register,
    start_worker,
    wait_for_event,
)
from tests._stubs import (
    AlwaysFailingWebSocket,
    BlockingWebSocket,
    DisconnectingWebSocket,
    GroupFailingWebSocket,
    SignallingWebSocket,
    SnapshotTimeoutBackend,
)

if typ.TYPE_CHECKING:
    import collections.abc as cabc


class _ObserverAbort(BaseException):
    """BaseException raised by the aborting observer."""


class _AbortingObserver:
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
        raise _ObserverAbort

    @staticmethod
    def record_queue_to_delivery(seconds: float) -> None:
        """Discard an enqueue-to-delivery duration."""
        del seconds


class _FailingFeed:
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


@pytest_asyncio.fixture
async def controller() -> cabc.AsyncIterator[WorkerController]:
    """Yield a controller and always stop it in teardown."""
    ctrl = WorkerController()
    try:
        yield ctrl
    finally:
        # Teardown must not mask a test failure with a second stop() error.
        with contextlib.suppress(Exception):
            await ctrl.stop()


@pytest.mark.asyncio
async def test_observer_records_bounded_delivery_observations(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Delivery failures must reach the observer with fixed labels and counts."""
    clock = ScriptedClock(100.0)
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=2, received=atlas_received)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    await register(conn_mgr, "atlas-gone", DisconnectingWebSocket(), "atlas")
    await register(
        conn_mgr, "atlas-slow", BlockingWebSocket(started=asyncio.Event()), "atlas"
    )
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")

    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})
    await feed.publish("zephyr", {"seq": 3})
    clock.now = 110.0

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        send_timeout=SEND_TIMEOUT,
        restart_delay=RESTART_DELAY,
        observer=observer,
        clock=clock,
    )

    await wait_for_event(atlas_received, "atlas announcements")
    await wait_for_event(zephyr_received, "the zephyr announcement")
    await controller.stop()

    per_announcement = [(OUTCOME_DISCONNECTED, 1), (OUTCOME_TIMEOUT, 1)]
    assert observer.failures == per_announcement * 2, (
        "each expected failure kind must be counted separately per announcement"
    )
    assert observer.dropped == 0, "expected failures must not count a dropped event"
    assert observer.restarts == 0, "expected failures must not count a restart"
    assert observer.spans == [CONSUME_SPAN, DELIVER_SPAN] * 3, (
        "each announcement must produce one consume span and one delivery span"
    )
    assert observer.latencies == [10.0, 10.0, 10.0], (
        "each dequeued announcement must report the exact enqueue-to-delivery "
        "duration measured with the injected clock"
    )


@pytest.mark.asyncio
async def test_observer_records_dropped_event_and_restart(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected failure must count one dropped event and one restart."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-failing", AlwaysFailingWebSocket(), "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
        observer=observer,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(zephyr_received, "delivery after the restart")
    await controller.stop()

    assert observer.dropped == 1, "the in-flight announcement must count as dropped"
    assert observer.restarts == 1, "the supervising loop must count its restart"
    assert not observer.failures, (
        "an unexpected failure must not be counted as a recipient failure"
    )
    assert observer.exits, "the scenario must close at least one observer span"
    assert all(exit_args == (None, None, None) for exit_args in observer.exits), (
        "observer spans must never receive an exception type, value, or traceback"
    )


@pytest.mark.asyncio
async def test_observer_failures_do_not_interrupt_delivery_or_supervision(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing telemetry sink must not change delivery or recovery."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-failing", AlwaysFailingWebSocket(), "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
        observer=FailingObserver(),
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(zephyr_received, "delivery with a failing observer")
    await controller.stop()

    assert zephyr_healthy.messages == [{"seq": 2}], (
        "delivery must continue when the observer raises"
    )
    assert sleep.delays == [RESTART_DELAY], (
        "supervision must continue when the observer raises"
    )
    assert len(error_records(caplog)) == 1, (
        "only the delivery failure may be logged at error level"
    )
    assert any(
        "Announcement observer" in message for message in debug_messages(caplog)
    ), "observer failures must be isolated and reported at debug level"


@pytest.mark.asyncio
async def test_dropped_event_not_counted_when_dequeue_fails(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A feed failure before an event is dequeued must not count a drop."""
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    feed = _FailingFeed()
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=typ.cast("AnnouncementFeed", feed),
        restart_delay=RESTART_DELAY,
        sleep=sleep,
        observer=observer,
    )
    await wait_for_event(feed.waiting, "the restarted feed wait")
    await controller.stop()

    assert observer.dropped == 0, (
        "no event was dequeued, so no dropped event may be counted"
    )
    assert not observer.latencies, (
        "no event reached delivery, so no duration may be recorded"
    )
    assert observer.restarts == 1, "the feed failure must still restart the loop"
    assert len(error_records(caplog)) == 1, (
        "the feed failure must be reported exactly once"
    )


@pytest.mark.asyncio
async def test_empty_room_still_emits_a_delivery_span(
    controller: WorkerController,
) -> None:
    """An announcement with no recipients must still close a delivery span."""
    clock = ScriptedClock(50.0)
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")

    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})
    clock.now = 57.5

    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        observer=observer,
        clock=clock,
    )

    await wait_for_event(zephyr_received, "the zephyr announcement")
    await controller.stop()

    assert observer.spans == [CONSUME_SPAN, DELIVER_SPAN] * 2, (
        "an empty room must still produce a delivery span for its announcement"
    )
    assert observer.latencies == [7.5, 7.5], (
        "an empty room must still report the exact enqueue-to-delivery duration"
    )


@pytest.mark.asyncio
async def test_snapshot_failure_emits_delivery_span_and_drops_event(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A snapshot failure must still close a delivery span and count the drop."""
    clock = ScriptedClock(100.0)
    feed = AnnouncementFeed(clock=clock)
    backend = SnapshotTimeoutBackend()
    conn_mgr = WebSocketConnectionManager(backend)
    observer = RecordingObserver()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})
    clock.now = 105.0

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
        observer=observer,
        clock=clock,
    )

    await wait_for_event(zephyr_received, "delivery after the snapshot recovered")
    await controller.stop()

    assert observer.spans == [CONSUME_SPAN, DELIVER_SPAN] * 2, (
        "a snapshot failure must still produce a delivery span"
    )
    assert observer.dropped == 1, "the dequeued event must count as dropped"
    assert observer.restarts == 1, "the snapshot failure must restart the loop"
    assert observer.latencies == [5.0, 5.0], (
        "a failed delivery must report the exact enqueue-to-delivery duration"
    )
    errors = error_records(caplog)
    assert len(errors) == 1, "the snapshot failure must be reported once"
    assert errors[0].exc_info is not None, (
        "the snapshot failure must be logged with a traceback"
    )
    assert isinstance(errors[0].exc_info[1], TimeoutError), (
        "the reported failure must be the backend snapshot timeout"
    )
    assert zephyr_healthy.messages == [{"seq": 2}], (
        "delivery must resume after the snapshot failure"
    )


@pytest.mark.asyncio
async def test_grouped_leaves_count_one_recipient_per_outcome(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Two disconnect leaves from one recipient must count as one recipient."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=1, received=atlas_received)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    grouped = GroupFailingWebSocket(
        falcon.WebSocketDisconnected(1001), falcon.WebSocketDisconnected(1002)
    )
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    await register(conn_mgr, "atlas-grouped", grouped, "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        observer=observer,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(zephyr_received, "the next announcement")
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}], (
        "the healthy recipient must still receive the announcement"
    )
    assert observer.failures == [(OUTCOME_DISCONNECTED, 1)], (
        "one recipient raising two disconnect leaves must count as one recipient"
    )
    assert error_records(caplog) == [], (
        "grouped expected leaves must not be logged as errors"
    )


@pytest.mark.asyncio
async def test_base_exception_from_observer_propagates(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """BaseException subclasses must propagate instead of being isolated."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    await register(conn_mgr, "atlas-failing", AlwaysFailingWebSocket(), "atlas")
    sleep = RecordingSleep()
    ctrl = WorkerController()
    task = await start_worker(
        ctrl,
        conn_mgr,
        feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
        observer=_AbortingObserver(),
    )
    await feed.publish("atlas", {"seq": 1})

    with pytest.raises(_ObserverAbort):
        await asyncio.wait_for(task, timeout=EVENT_WAIT_TIMEOUT)
    # WorkerController.stop() surfaces only Exception, so the BaseException
    # ends the task without becoming a lifecycle error.
    await ctrl.stop()
    assert len(error_records(caplog)) == 1, (
        "the delivery failure must still be reported before the observer aborts"
    )


@pytest.mark.asyncio
async def test_stop_with_observer_cancels_cleanly(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Cancellation must propagate while an observer span is active."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    task = await start_worker(
        controller,
        conn_mgr,
        feed,
        restart_delay=RESTART_DELAY,
        observer=observer,
    )
    await asyncio.sleep(0)
    await controller.stop()

    assert task.cancelled(), "cancellation must stop the worker with an observer"
    assert observer.restarts == 0, "shutdown must not count a restart"
    assert error_records(caplog) == [], "cancellation must not be logged as an error"
