"""Reference announcement consumer for queued workspace events.

``announcement_worker`` consumes ``AnnouncementFeed`` events and delivers each
one to its workspace's recipients through ``WebSocketConnectionManager``. Every
send is bounded by ``send_timeout``; disconnects and send timeouts are expected
recipient churn, while any other failure is logged with a traceback and
restarts the consuming loop after ``restart_delay``. Cancellation propagates,
so ``WorkerController.stop()`` shuts the worker down cleanly during the ASGI
lifespan.

The worker is registered through ``falcon_pachinko.worker`` and
``WorkerController`` for lifecycle, consumes the reference ``AnnouncementFeed``,
and optionally reports through ``observability.AnnouncementObserver`` spans,
counters, and the injected clock. Room membership is resolved once per
announcement, and an announcement that fails unexpectedly is dropped rather
than replayed.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import math
import time
import typing as typ

import falcon

from falcon_pachinko import worker

from .observability import (
    CONSUME_SPAN,
    DELIVER_SPAN,
    OUTCOME_DISCONNECTED,
    OUTCOME_TIMEOUT,
    AnnouncementObserver,
    NullAnnouncementObserver,
)
from .resources import _workspace_room

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import contextlib
    import types

    from falcon_pachinko import WebSocketConnectionManager
    from falcon_pachinko.protocols import WebSocketLike

    from .services import Announcement, AnnouncementFeed

__all__ = ["announcement_worker"]

logger = logging.getLogger(__name__)

#: Maximum time to wait for one recipient's send. A socket that cannot accept
#: an announcement within this window is treated as a delivery failure, so one
#: unresponsive recipient cannot stall the consumer shared by every workspace.
_SEND_TIMEOUT_SECONDS = 5.0

#: Delay before the consuming loop restarts after an unexpected failure. Long
#: enough to stop a persistently failing loop from spinning, short enough that
#: a transient fault does not visibly interrupt announcements.
_RESTART_DELAY_SECONDS = 1.0

_NULL_OBSERVER = NullAnnouncementObserver()


@dc.dataclass(frozen=True, slots=True)
class _DeliveryPolicy:
    """Resolved delivery, supervision, and observation options.

    Bundling the options keeps the helper signatures small and ensures the
    consumer and the supervising loop observe the same values.
    """

    send_timeout: float
    restart_delay: float
    sleep: cabc.Callable[[float], cabc.Awaitable[None]] = asyncio.sleep
    observer: AnnouncementObserver = _NULL_OBSERVER
    clock: cabc.Callable[[], float] = time.monotonic


class _AnnouncementDeliveryError(Exception):
    """Recipients failed for a reason other than a disconnect or send timeout."""


def _validate_delivery_policy(send_timeout: float, restart_delay: float) -> None:
    """Reject policy values that would silently disable delivery or supervision.

    Raises
    ------
    ValueError
        If ``send_timeout`` is not positive and finite, or ``restart_delay``
        is negative or not finite.
    """
    # Infinity is rejected with the same comparison as NaN: an infinite send
    # deadline never expires, and an infinite restart delay never recovers.
    if not math.isfinite(send_timeout) or send_timeout <= 0:
        msg = f"send_timeout must be positive and finite, got {send_timeout!r}"
        raise ValueError(msg)
    if not math.isfinite(restart_delay) or restart_delay < 0:
        msg = f"restart_delay must be finite and non-negative, got {restart_delay!r}"
        raise ValueError(msg)


def _observe(call: cabc.Callable[..., object], *args: object) -> None:
    """Call an observer hook, isolating telemetry faults from delivery."""
    try:
        call(*args)
    except Exception:
        logger.debug("Announcement observer call failed", exc_info=True)


class _SafeSpan:
    """Enter an observer span without letting telemetry faults affect delivery."""

    def __init__(self, observer: AnnouncementObserver, operation: str) -> None:
        """Keep the observer and the bounded operation name."""
        self._observer = observer
        self._operation = operation
        self._span: contextlib.AbstractContextManager[None] | None = None

    def __enter__(self) -> None:
        """Start the observer's span, isolating any telemetry failure."""
        try:
            span = self._observer.span(self._operation)
            span.__enter__()
        except Exception:
            logger.debug("Announcement observer failed to start a span", exc_info=True)
            return
        self._span = span

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: types.TracebackType | None,
    ) -> None:
        """Finish the span without exposing or suppressing an exception.

        The observer boundary excludes exception values and tracebacks, so the
        span always finishes as a success. The worker's own ERROR record keeps
        the failure and its traceback for operators.
        """
        del exc_type, exc, traceback
        span = self._span
        if span is None:
            return
        try:
            span.__exit__(None, None, None)
        except Exception:
            logger.debug("Announcement observer failed to finish a span", exc_info=True)


async def _send_to_recipient(
    websocket: WebSocketLike,
    payload: dict[str, object],
    send_timeout: float,
) -> None:
    """Send one announcement within the configured per-recipient deadline."""
    await asyncio.wait_for(websocket.send_media(payload), send_timeout)


def _failure_outcomes(
    failure: BaseException,
) -> tuple[set[str], list[BaseException]]:
    """Classify one recipient's failure into bounded outcomes and unexpected leaves.

    Nested ``BaseExceptionGroup`` leaves are inspected individually, so a
    recipient that reports its own group of disconnects or timeouts stays an
    expected delivery failure. Cancellation and other non-``Exception`` leaves
    are re-raised rather than absorbed.

    Returns
    -------
    tuple[set[str], list[BaseException]]
        The bounded outcomes this recipient experienced, and its unexpected
        leaves.
    """
    outcomes: set[str] = set()
    unexpected: list[BaseException] = []
    pending = [failure]
    while pending:
        item = pending.pop()
        match item:
            case BaseExceptionGroup():
                pending.extend(item.exceptions)
            case falcon.WebSocketDisconnected():
                outcomes.add(OUTCOME_DISCONNECTED)
            case TimeoutError():
                outcomes.add(OUTCOME_TIMEOUT)
            case Exception():
                unexpected.append(item)
            case _:
                raise item
    return outcomes, unexpected


def _classify_failures(
    failures: list[BaseException],
) -> tuple[int, int, list[BaseException]]:
    """Count affected recipients per expected outcome and collect unexpected leaves.

    Each top-level entry corresponds to one recipient, so a recipient whose
    send raises a group of two disconnects counts as one disconnected
    recipient, not two.

    Returns
    -------
    tuple[int, int, list[BaseException]]
        Disconnected and timed-out recipient counts, and the unexpected leaves.
    """
    disconnected = 0
    timeouts = 0
    unexpected: list[BaseException] = []
    for failure in failures:
        outcomes, leaves = _failure_outcomes(failure)
        if OUTCOME_DISCONNECTED in outcomes:
            disconnected += 1
        if OUTCOME_TIMEOUT in outcomes:
            timeouts += 1
        unexpected.extend(leaves)
    return disconnected, timeouts, unexpected


def _record_expected_failures(
    disconnected: int,
    timeouts: int,
    observer: AnnouncementObserver,
) -> None:
    """Log and count expected recipient failures with distinct outcomes."""
    if disconnected:
        # The count is logged without the workspace identifier so retained logs
        # cannot identify a customer.
        logger.debug("Skipped %d disconnected recipient(s)", disconnected)
        _observe(observer.record_delivery_failure, OUTCOME_DISCONNECTED, disconnected)
    if timeouts:
        logger.debug("Skipped %d unresponsive recipient(s)", timeouts)
        _observe(observer.record_delivery_failure, OUTCOME_TIMEOUT, timeouts)


def _raise_unexpected(unexpected: list[BaseException]) -> None:
    """Raise a delivery error when unexpected failures remain.

    Raises
    ------
    _AnnouncementDeliveryError
        If one or more recipients fail for a reason other than a disconnect or
        a send timeout. The original failure, or an ``ExceptionGroup`` of them,
        is attached as the cause.
    """
    if not unexpected:
        return
    if len(unexpected) == 1:
        msg = "one unexpected announcement delivery failure"
        raise _AnnouncementDeliveryError(msg) from typ.cast("Exception", unexpected[0])
    msg = f"{len(unexpected)} unexpected announcement delivery failures"
    raise _AnnouncementDeliveryError(msg) from ExceptionGroup(
        msg, typ.cast("list[Exception]", unexpected)
    )


async def _send_announcement(
    recipients: cabc.Sequence[WebSocketLike],
    payload: dict[str, object],
    policy: _DeliveryPolicy,
) -> None:
    """Send to every recipient, absorbing expected recipient failures.

    Every send is attempted before the failures are classified. Disconnects and
    per-send timeouts are counted and skipped; any other failure is re-raised,
    after all recipients have been attempted, so the supervising loop can
    report and recover from it.
    """
    results = await asyncio.gather(
        *(
            _send_to_recipient(recipient, payload, policy.send_timeout)
            for recipient in recipients
        ),
        return_exceptions=True,
    )
    failures = [result for result in results if isinstance(result, BaseException)]
    disconnected, timeouts, unexpected = _classify_failures(failures)
    _record_expected_failures(disconnected, timeouts, policy.observer)
    _raise_unexpected(unexpected)


async def _deliver_announcement(
    conn_mgr: WebSocketConnectionManager,
    workspace_id: str,
    payload: dict[str, object],
    policy: _DeliveryPolicy,
) -> None:
    """Deliver one announcement, absorbing expected recipient failures.

    Room membership is resolved once, before any send. A backend failure while
    listing recipients therefore propagates to the supervising loop instead of
    being counted as a recipient that stopped accepting frames, and every send
    below uses that same snapshot. The delivery span covers the room snapshot
    and the sends, so it is emitted for every dequeued announcement, including
    one whose room is empty or whose snapshot fails.
    """
    room = _workspace_room(workspace_id)
    with _SafeSpan(policy.observer, DELIVER_SPAN):
        recipients = [websocket async for websocket in conn_mgr.connections(room=room)]
        if not recipients:
            return
        await _send_announcement(recipients, payload, policy)


@dc.dataclass(slots=True)
class _ConsumeState:
    """Track whether the current consuming attempt dequeued an announcement."""

    announcement: Announcement | None = None


def _queue_duration(
    clock: cabc.Callable[[], float],
    enqueued_at: float | None,
) -> float | None:
    """Measure the enqueue-to-delivery duration, isolating clock faults.

    A failing clock, or an announcement published while the feed clock failed,
    is telemetry-only: it is logged at DEBUG and yields no duration, so
    delivery, supervision, and dropped-event counting continue unchanged.

    Returns
    -------
    float | None
        The elapsed duration, or ``None`` when no reliable duration exists.
    """
    if enqueued_at is None:
        return None
    try:
        return clock() - enqueued_at
    except Exception:
        logger.debug("Announcement clock failed", exc_info=True)
        return None


def _observe_queue_duration(
    observer: AnnouncementObserver,
    clock: cabc.Callable[[], float],
    enqueued_at: float,
) -> None:
    """Report one enqueue-to-delivery duration when the clock is available."""
    duration = _queue_duration(clock, enqueued_at)
    if duration is not None:
        _observe(observer.record_queue_to_delivery, duration)


async def _consume_one(
    conn_mgr: WebSocketConnectionManager,
    announcement_feed: AnnouncementFeed,
    policy: _DeliveryPolicy,
    state: _ConsumeState,
) -> None:
    """Dequeue one announcement, deliver it, and record its queue duration."""
    # The consume span covers only the wait for the next feed event. Queue age
    # is measured separately from the feed's enqueue time.
    with _SafeSpan(policy.observer, CONSUME_SPAN):
        announcement = await announcement_feed.next_event()
    state.announcement = announcement
    try:
        await _deliver_announcement(
            conn_mgr,
            announcement.workspace_id,
            announcement.payload,
            policy,
        )
    finally:
        # Enqueue to delivery completion: this includes the queue wait and the
        # delivery attempt, and excludes time before publish.
        _observe_queue_duration(
            policy.observer,
            policy.clock,
            announcement.enqueued_at,
        )


async def _recover(
    policy: _DeliveryPolicy,
    state: _ConsumeState,
    failure: Exception,
) -> None:
    """Report ``failure``, then wait and count one restart."""
    # This consumer serves every workspace, so any escaping delivery failure
    # would permanently stop unrelated users' announcements.
    logger.error(
        "Announcement worker failed; restarting in %s seconds",
        policy.restart_delay,
        exc_info=failure,
    )
    if state.announcement is not None:
        _observe(policy.observer.record_dropped_event)
    await policy.sleep(policy.restart_delay)
    _observe(policy.observer.record_restart)


async def _run_announcement_worker(
    *,
    conn_mgr: WebSocketConnectionManager,
    announcement_feed: AnnouncementFeed,
    policy: _DeliveryPolicy,
) -> None:
    """Dequeue, deliver, and supervise announcements until cancelled.

    The loop keeps dequeue, delivery, and supervision together so a restart
    reuses the injected feed, connection manager, and policy without any
    re-registration. Observation and logging live in helpers, keeping the loop
    to those three responsibilities. Splitting supervision out would duplicate
    the retry loop or require a second controller, so the coupling is
    deliberate.
    """
    while True:
        state = _ConsumeState()
        try:
            await _consume_one(conn_mgr, announcement_feed, policy, state)
        except Exception as failure:  # ruff: ignore[blind-except] - reported and restarted below
            await _recover(policy, state, failure)


# Explicit policy options keep the example adaptable; they are keyword-only.
# @codescene(disable:"Excess Number of Function Arguments") #270 delivery policy
@worker
# pylint: disable-next=too-many-arguments  # delivery and supervision policy is explicit
def announcement_worker(  # ruff: ignore[too-many-arguments] - delivery and supervision policy is explicit
    *,
    conn_mgr: WebSocketConnectionManager,
    announcement_feed: AnnouncementFeed,
    send_timeout: float = _SEND_TIMEOUT_SECONDS,
    restart_delay: float = _RESTART_DELAY_SECONDS,
    sleep: cabc.Callable[[float], cabc.Awaitable[None]] = asyncio.sleep,
    observer: AnnouncementObserver = _NULL_OBSERVER,
    clock: cabc.Callable[[], float] = time.monotonic,
) -> cabc.Coroutine[object, object, None]:
    """Broadcast feed updates to everyone listening within a workspace.

    Delivery is best effort: a recipient that has disconnected, or that does
    not accept an announcement within ``send_timeout`` seconds, is skipped and
    the remaining recipients still receive the announcement. Unexpected
    failures are logged with a traceback and the consuming loop is restarted
    after ``restart_delay`` seconds.

    An announcement that was dequeued when an unexpected failure occurred is
    dropped rather than requeued, so recovery does not replay it. Cancellation
    (and therefore lifespan shutdown through ``WorkerController.stop()``)
    propagates without being treated as a failure.

    The policy is validated before the coroutine is created, so
    ``WorkerController.start()`` raises ``ValueError`` for a non-positive or
    non-finite ``send_timeout`` or a negative or non-finite ``restart_delay``
    instead of scheduling a worker that could never deliver or recover.

    The seven keyword-only options keep the delivery, supervision, and
    observation policy explicit at the call site. The example deliberately
    avoids a settings object so every knob and its default is visible in one
    place.

    Parameters
    ----------
    conn_mgr : WebSocketConnectionManager
        Connection manager that owns the workspace rooms.
    announcement_feed : AnnouncementFeed
        Feed supplying ``(workspace_id, payload)`` announcements in order.
    send_timeout : float, optional
        Maximum seconds to await each recipient's ``send_media`` call. A
        recipient that exceeds it is skipped as a delivery failure.
    restart_delay : float, optional
        Seconds to await before restarting the consuming loop after an
        unexpected failure.
    sleep : Callable[[float], Awaitable[None]], optional
        Awaitable sleep function used for ``restart_delay``. Injecting it lets
        tests observe the delay without waiting for it.
    observer : AnnouncementObserver, optional
        Telemetry sink for spans and bounded counters. The default discards
        every observation. Observer methods that raise ``Exception`` are
        isolated; ``BaseException`` subclasses propagate.
    clock : Callable[[], float], optional
        Monotonic clock used to measure enqueue-to-delivery durations. Inject
        the same clock as the feed so recorded durations share one time base.

    Returns
    -------
    collections.abc.Coroutine[object, object, None]
        The coroutine that consumes the announcement feed.
    """
    _validate_delivery_policy(send_timeout, restart_delay)
    return _run_announcement_worker(
        conn_mgr=conn_mgr,
        announcement_feed=announcement_feed,
        policy=_DeliveryPolicy(
            send_timeout=send_timeout,
            restart_delay=restart_delay,
            sleep=sleep,
            observer=observer,
            clock=clock,
        ),
    )
