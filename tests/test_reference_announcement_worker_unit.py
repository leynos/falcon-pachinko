"""Regression tests for the reference announcement worker's failure policy."""

from __future__ import annotations

import asyncio
import contextlib
import logging
import math
import time
import typing as typ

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
    DEADLINE_UPPER_BOUND,
    RESTART_DELAY,
    SEND_TIMEOUT,
    WORKER_LOGGER,
    FailingObserver,
    RecordingObserver,
    RecordingSleep,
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
    FailingOnceWebSocket,
    RecordingWebSocket,
    SignallingWebSocket,
    SnapshotTimeoutBackend,
)

if typ.TYPE_CHECKING:  # pragma: no cover - typing helpers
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
async def test_disconnect_keeps_announcements_flowing_to_other_workspaces(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A disconnected recipient must not stop delivery to other rooms."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=2, received=atlas_received)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    await register(conn_mgr, "atlas-gone", DisconnectingWebSocket(), "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})
    await feed.publish("zephyr", {"seq": 3})

    await wait_for_event(atlas_received, "atlas announcements")
    await wait_for_event(zephyr_received, "zephyr announcement")
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}, {"seq": 2}], (
        "the healthy atlas recipient must receive both announcements in order"
    )
    assert zephyr_healthy.messages == [{"seq": 3}], (
        "the zephyr recipient must still receive its announcement"
    )
    assert error_records(caplog) == [], (
        "expected disconnects must not be logged as errors"
    )
    assert "Skipped 1 disconnected recipient(s)" in debug_messages(caplog), (
        "a disconnect must be reported distinctly from a send timeout"
    )


@pytest.mark.asyncio
async def test_grouped_disconnects_keep_announcements_flowing(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A grouped disconnect failure must be handled like a lone one."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=2, received=atlas_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    await register(conn_mgr, "atlas-gone-1", DisconnectingWebSocket(), "atlas")
    await register(conn_mgr, "atlas-gone-2", DisconnectingWebSocket(), "atlas")

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})

    await wait_for_event(atlas_received, "atlas announcements")
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}, {"seq": 2}], (
        "the healthy atlas recipient must receive both announcements in order"
    )
    assert error_records(caplog) == [], (
        "grouped disconnects must not be logged as errors"
    )
    assert "Skipped 2 disconnected recipient(s)" in debug_messages(caplog), (
        "a grouped disconnect must be reported once with its recipient count"
    )


@pytest.mark.asyncio
async def test_unresponsive_recipient_does_not_stall_the_consumer(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A recipient that never accepts a send must not block the shared feed."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    started = asyncio.Event()
    await register(
        conn_mgr, "atlas-blocking", BlockingWebSocket(started=started), "atlas"
    )
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=1, received=atlas_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        send_timeout=SEND_TIMEOUT,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(atlas_received, "the healthy atlas recipient")
    await wait_for_event(zephyr_received, "delivery after the send timeout")
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}], (
        "the healthy atlas recipient must still receive the announcement"
    )
    assert zephyr_healthy.messages == [{"seq": 2}], (
        "consumption must continue after an unresponsive recipient"
    )
    assert error_records(caplog) == [], (
        "a send timeout must be treated as a best-effort delivery failure"
    )
    assert "Skipped 1 unresponsive recipient(s)" in debug_messages(caplog), (
        "a send timeout must be reported distinctly from a disconnect"
    )


def _faulty_recipient(kind: str) -> RecordingWebSocket:
    """Build the faulty recipient double named by a generated fault kind."""
    if kind == "disconnect":
        return DisconnectingWebSocket()
    return BlockingWebSocket(started=asyncio.Event())


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("fault_kinds", "expected_debug"),
    [
        (("timeout", "timeout"), ("Skipped 2 unresponsive recipient(s)",)),
        (
            ("timeout", "disconnect"),
            (
                "Skipped 1 disconnected recipient(s)",
                "Skipped 1 unresponsive recipient(s)",
            ),
        ),
    ],
)
async def test_expected_failure_group_keeps_announcements_flowing(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
    fault_kinds: tuple[str, ...],
    expected_debug: tuple[str, ...],
) -> None:
    """A grouped expected failure must not stop later announcements."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    atlas_received = asyncio.Event()
    atlas_healthy = SignallingWebSocket(expected=2, received=atlas_received)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-healthy", atlas_healthy, "atlas")
    for index, kind in enumerate(fault_kinds):
        await register(
            conn_mgr, f"atlas-faulty-{index}", _faulty_recipient(kind), "atlas"
        )
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        send_timeout=SEND_TIMEOUT,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})
    await feed.publish("zephyr", {"seq": 3})

    await wait_for_event(atlas_received, "atlas announcements")
    await wait_for_event(zephyr_received, "zephyr announcement")
    await controller.stop()

    assert atlas_healthy.messages == [{"seq": 1}, {"seq": 2}], (
        "the healthy atlas recipient must receive both announcements in order"
    )
    assert zephyr_healthy.messages == [{"seq": 3}], (
        "the zephyr recipient must receive its announcement after the expected group"
    )
    assert not sleep.delays, "expected failures must not restart the worker"
    assert error_records(caplog) == [], (
        "an expected failure group must not be logged as an error"
    )
    messages = debug_messages(caplog)
    for expected in expected_debug:
        assert expected in messages, (
            "each expected failure kind must be reported distinctly"
        )


@pytest.mark.asyncio
async def test_backend_snapshot_timeout_is_reported_and_worker_restarts(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A backend timeout must reach supervision instead of skipping delivery."""
    feed = AnnouncementFeed()
    backend = SnapshotTimeoutBackend()
    conn_mgr = WebSocketConnectionManager(backend)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(zephyr_received, "delivery after the backend recovered")
    await controller.stop()

    assert zephyr_healthy.messages == [{"seq": 2}], (
        "the event dequeued when the backend failed must be dropped, not replayed"
    )
    assert sleep.delays == [RESTART_DELAY], (
        "a backend timeout must restart the consuming loop"
    )
    errors = error_records(caplog)
    assert len(errors) == 1, "the backend timeout must be reported once"
    assert errors[0].exc_info is not None, "the failure must be logged with a traceback"
    assert isinstance(errors[0].exc_info[1], TimeoutError), (
        "the reported failure must be the backend timeout, not a recipient failure"
    )
    assert backend.snapshot_calls >= 2, (
        "the worker must take a snapshot for each attempted announcement"
    )


@pytest.mark.asyncio
async def test_configured_send_timeout_cancels_the_blocked_send(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """The configured deadline must cancel a blocked send well before shutdown."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    started = asyncio.Event()
    blocking = BlockingWebSocket(started=started)
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-blocking", blocking, "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        send_timeout=SEND_TIMEOUT,
    )
    started_at = time.monotonic()
    await feed.publish("atlas", {"seq": 1})
    await wait_for_event(started, "the in-flight broadcast")
    # This proves the per-send deadline fired: the worker is still running, and
    # only ``wait_for`` can cancel the blocked send before ``stop()``.
    await wait_for_event(blocking.cancelled, "the per-send deadline")
    elapsed = time.monotonic() - started_at
    assert elapsed < DEADLINE_UPPER_BOUND, (
        "the blocked send must be cancelled by the configured timeout, not by "
        "the one-second restart delay or the five-second default"
    )
    await feed.publish("zephyr", {"seq": 2})
    await wait_for_event(zephyr_received, "the announcement after the timeout")
    await controller.stop()

    assert not blocking.messages, "the blocked recipient must not record a delivery"
    assert zephyr_healthy.messages == [{"seq": 2}], (
        "consumption must continue after the configured deadline cancels a send"
    )
    assert error_records(caplog) == [], (
        "a cancelled send must not be logged as an error"
    )


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("policy", "match"),
    [
        ({"send_timeout": -1.0}, "send_timeout must be positive and finite"),
        ({"send_timeout": 0.0}, "send_timeout must be positive and finite"),
        ({"send_timeout": math.nan}, "send_timeout must be positive and finite"),
        ({"send_timeout": math.inf}, "send_timeout must be positive and finite"),
        ({"send_timeout": -math.inf}, "send_timeout must be positive and finite"),
        ({"restart_delay": -0.5}, "restart_delay must be finite and non-negative"),
        ({"restart_delay": math.nan}, "restart_delay must be finite and non-negative"),
        ({"restart_delay": math.inf}, "restart_delay must be finite and non-negative"),
        (
            {"restart_delay": -math.inf},
            "restart_delay must be finite and non-negative",
        ),
    ],
)
async def test_invalid_policy_is_rejected_at_startup(
    controller: WorkerController,
    policy: dict[str, float],
    match: str,
) -> None:
    """An invalid policy must fail startup instead of degrading delivery."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()

    with pytest.raises(ValueError, match=match):
        await controller.start(
            announcement_worker,
            conn_mgr=conn_mgr,
            announcement_feed=feed,
            **policy,
        )


@pytest.mark.asyncio
async def test_unexpected_failure_is_logged_and_worker_restarts(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected failure must be reported and consumption must resume."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    failing = FailingOnceWebSocket()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-failing", failing, "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(zephyr_received, "delivery after the restart")
    await controller.stop()

    assert zephyr_healthy.messages == [{"seq": 2}], (
        "the zephyr recipient must receive the event queued after the failure"
    )
    assert not failing.messages, "the dequeued event must be dropped, not replayed"
    assert sleep.delays == [RESTART_DELAY], (
        "the worker must wait the configured restart delay"
    )
    errors = error_records(caplog)
    assert len(errors) == 1, "the unexpected failure must be logged once"
    assert errors[0].exc_info is not None, "the failure must be logged with a traceback"


@pytest.mark.asyncio
async def test_mixed_group_reports_unexpected_leaf_and_resumes(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """An unexpected leaf beside a disconnect must still reach supervision."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    zephyr_received = asyncio.Event()
    zephyr_healthy = SignallingWebSocket(expected=1, received=zephyr_received)
    await register(conn_mgr, "atlas-gone", DisconnectingWebSocket(), "atlas")
    await register(conn_mgr, "atlas-failing", FailingOnceWebSocket(), "atlas")
    await register(conn_mgr, "zephyr-healthy", zephyr_healthy, "zephyr")
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("zephyr", {"seq": 2})

    await wait_for_event(zephyr_received, "delivery after the restart")
    await controller.stop()

    assert zephyr_healthy.messages == [{"seq": 2}], (
        "the zephyr recipient must receive the event queued after the failure"
    )
    assert sleep.delays == [RESTART_DELAY], (
        "the worker must wait the configured restart delay"
    )
    assert len(error_records(caplog)) == 1, (
        "the mixed group must report exactly one unexpected failure"
    )


@pytest.mark.asyncio
async def test_stop_during_empty_feed_wait_is_cancelled_cleanly(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shutdown while waiting for an event must not be treated as a failure."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    task = await start_worker(
        controller,
        conn_mgr,
        feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
    )
    # Yield once so the worker reaches the empty-feed wait before it is
    # cancelled; otherwise this would only prove that a never-run task stops.
    await asyncio.sleep(0)
    await controller.stop()

    assert task.done(), "the worker task must finish during shutdown"
    assert task.cancelled(), (
        "cancellation during the empty-feed wait must stop the worker"
    )
    assert not sleep.delays, "shutdown must not start a restart delay"
    assert error_records(caplog) == [], "cancellation must not be logged as an error"


@pytest.mark.asyncio
async def test_stop_during_in_flight_broadcast_is_cancelled_cleanly(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shutdown mid-broadcast must cancel the send rather than restart it."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    started = asyncio.Event()
    await register(
        conn_mgr, "atlas-blocking", BlockingWebSocket(started=started), "atlas"
    )
    sleep = RecordingSleep()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    task = await start_worker(
        controller,
        conn_mgr,
        feed,
        restart_delay=RESTART_DELAY,
        sleep=sleep,
    )
    await feed.publish("atlas", {"seq": 1})
    await wait_for_event(started, "the in-flight broadcast")

    await controller.stop()

    assert task.done(), "the worker task must finish during shutdown"
    assert task.cancelled(), (
        "cancellation during the in-flight broadcast must stop the worker"
    )
    assert not sleep.delays, "shutdown must not start a restart delay"
    assert error_records(caplog) == [], "cancellation must not be logged as an error"


@pytest.mark.asyncio
async def test_stop_during_restart_delay_is_cancelled_cleanly(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Shutdown during the restart delay must stop the worker quietly."""
    feed = AnnouncementFeed()
    conn_mgr = WebSocketConnectionManager()
    await register(conn_mgr, "atlas-failing", FailingOnceWebSocket(), "atlas")
    restart_started = asyncio.Event()

    async def blocking_sleep(delay: float) -> None:
        """Signal that the restart delay has begun, then wait for cancellation."""
        assert delay == RESTART_DELAY, "the worker must use the configured delay"
        restart_started.set()
        await asyncio.Event().wait()

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    task = await start_worker(
        controller,
        conn_mgr,
        feed,
        restart_delay=RESTART_DELAY,
        sleep=blocking_sleep,
    )
    await feed.publish("atlas", {"seq": 1})
    await wait_for_event(restart_started, "the restart delay")

    await controller.stop()

    assert task.done(), "the worker task must finish during shutdown"
    assert task.cancelled(), (
        "cancellation during the restart delay must stop the worker"
    )
    assert len(error_records(caplog)) == 1, (
        "only the failure that triggered the restart may be reported"
    )


@pytest.mark.asyncio
async def test_observer_records_bounded_delivery_observations(
    controller: WorkerController,
    caplog: pytest.LogCaptureFixture,
) -> None:
    """Delivery failures must reach the observer with fixed labels and counts."""
    feed = AnnouncementFeed()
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

    caplog.set_level(logging.DEBUG, logger=WORKER_LOGGER)
    await controller.start(
        announcement_worker,
        conn_mgr=conn_mgr,
        announcement_feed=feed,
        send_timeout=SEND_TIMEOUT,
        restart_delay=RESTART_DELAY,
        observer=observer,
    )
    await feed.publish("atlas", {"seq": 1})
    await feed.publish("atlas", {"seq": 2})
    await feed.publish("zephyr", {"seq": 3})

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
