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
from examples.reference_app.services import AnnouncementFeed
from examples.reference_app.workers import announcement_worker
from falcon_pachinko.websocket import WebSocketConnectionManager
from falcon_pachinko.workers import WorkerController
from tests._reference_worker_support import (
    EVENT_WAIT_TIMEOUT,
    RESTART_DELAY,
    SEND_TIMEOUT,
    WORKER_LOGGER,
    AbortingObserver,
    BarrierRecordingWebSocket,
    ClockAdvancingBlockingWebSocket,
    ClockAdvancingSignallingWebSocket,
    FailingClock,
    FailingFeed,
    FailingObserver,
    ObserverAbort,
    PublishFailingClock,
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
    feed = FailingFeed()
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
    assert isinstance(errors[0].exc_info, tuple), (
        "the snapshot failure must be logged with a traceback"
    )
    assert isinstance(errors[0].exc_info[1], TimeoutError), (
        "the reported failure must be the backend snapshot timeout"
    )
    assert zephyr_healthy.messages == [{"seq": 2}], (
        "delivery must resume after the snapshot failure"
    )


@pytest.mark.asyncio
async def test_queue_duration_includes_delivery_time(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A send that advances the clock must extend the reported duration."""
    clock = ScriptedClock(100.0)
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    received = asyncio.Event()
    recipient = ClockAdvancingSignallingWebSocket(
        clock, 3.0, expected=1, received=received
    )
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-healthy", recipient, "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})
    clock.now = 110.0

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        observer=observer,
        clock=clock,
    )
    await wait_for_event(received, "the clock-advancing delivery")
    await wait_for_event(zephyr_received, "the announcement after the slow send")
    await controller.stop()

    assert observer.latencies == [13.0, 13.0], (
        "the duration must include the delivery time, not stop at dequeue"
    )
    assert error_records(caplog) == [], (
        "a successful slow delivery must not be logged as an error"
    )


@pytest.mark.asyncio
async def test_queue_duration_includes_timed_out_delivery_time(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A timed-out send must still contribute its elapsed clock advance."""
    clock = ScriptedClock(100.0)
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(
        conn_mgr, "atlas-slow", ClockAdvancingBlockingWebSocket(clock, 5.0), "atlas"
    )
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})
    clock.now = 110.0
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        send_timeout=SEND_TIMEOUT,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
        observer=observer,
        clock=clock,
    )
    await wait_for_event(zephyr_received, "delivery after the timed-out send")
    await controller.stop()

    assert observer.latencies == [15.0, 15.0], (
        "the timed-out delivery must include its clock advance in the duration"
    )
    assert observer.restarts == 0, "a send timeout must not restart the worker"
    assert error_records(caplog) == [], "a send timeout must not be logged as an error"


@pytest.mark.asyncio
async def test_queue_duration_includes_time_blocked_in_send(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clock advance while a send is blocked must reach the duration."""
    clock = ScriptedClock(100.0)
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    blocked = BarrierRecordingWebSocket()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-blocked", blocked, "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})
    clock.now = 110.0

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        observer=observer,
        clock=clock,
    )
    await wait_for_event(blocked.blocked, "the blocked atlas send")
    # The atlas send is still waiting, so the worker has not dequeued zephyr
    # yet. Advance the clock while atlas is blocked, then release it.
    clock.now += 7.0
    blocked.released.set()
    await wait_for_event(zephyr_received, "the zephyr announcement")
    await controller.stop()

    # Both events were enqueued at 100.0 and the worker clock is now 117.0, but
    # the atlas completion happened while it was still blocked at 117.0: a
    # dequeue-time-only implementation would report 10.0.
    assert observer.latencies == [17.0, 17.0], (
        "the blocked send must report the clock advance made while it waited"
    )
    assert error_records(caplog) == [], "a released send must not be an error"


@pytest.mark.asyncio
async def test_publication_clock_failure_still_delivers(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A clock failure while publishing must not block or drop delivery."""
    clock = PublishFailingClock()
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=2, received=atlas_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")

    caplog.set_level(logging.DEBUG)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        observer=observer,
        clock=clock,
    )
    clock.now = 42.0
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})

    await wait_for_event(atlas_received, "delivery despite the publish clock")
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}, {"seq": 2}], (
        "announcements published without a timestamp must still be delivered"
    )
    assert observer.dropped == 0, "a delivered announcement must not be dropped"
    assert not observer.latencies, (
        "an announcement with no enqueue time must not fabricate a duration"
    )
    assert error_records(caplog) == [], "a publish clock fault must not be an error"
    assert any(
        record.levelno == logging.DEBUG
        and record.name == "examples.reference_app.services"
        and "Announcement feed clock failed" in record.getMessage()
        for record in caplog.records
    ), "the publish clock fault must be logged by the feed at debug level"


@pytest.mark.asyncio
async def test_clock_failure_does_not_drop_or_restart(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A failing clock must not change delivery, dropping, or supervision."""
    clock = FailingClock()
    feed = AnnouncementFeed(clock=clock)
    conn_mgr = WebSocketConnectionManager()
    observer = RecordingObserver()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=2, received=atlas_received)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})
    await feed.publish("zephyr", {"seq": 3})
    clock.fail = True
    sleep = RecordingSleep()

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
    await wait_for_event(atlas_received, "atlas announcements with a failing clock")
    await wait_for_event(
        zephyr_received, "the zephyr announcement after the clock failed"
    )
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}, {"seq": 2}], (
        "delivery must continue when the clock fails"
    )
    assert zephyr_healthy.messages == [{"seq": 3}], (
        "later announcements must still be delivered when the clock fails"
    )
    assert observer.dropped == 0, "a delivered announcement must not count as dropped"
    assert not sleep.delays, "a clock failure must not restart the worker"
    assert error_records(caplog) == [], "a clock failure must not be an error"
    assert not observer.latencies, "a failed clock must yield no duration"
    assert any(
        "Announcement clock failed" in message for message in debug_messages(caplog)
    ), "the clock fault must be logged at debug level"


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
        observer=AbortingObserver(),
    )
    await feed.publish("atlas", {"seq": 1})

    with pytest.raises(ObserverAbort):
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
