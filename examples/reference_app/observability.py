"""Optional telemetry hooks for the reference announcement worker.

The library stays telemetry-agnostic. The reference application exposes a
small, fixed observation surface so an application can forward announcement
delivery events to its own metrics and tracing backend without the worker
depending on one. Every observation carries a bounded name: payloads, workspace
or connection identifiers, and exception values never cross this boundary.
"""

from __future__ import annotations

import contextlib
import typing as typ

__all__ = [
    "CONSUME_SPAN",
    "DELIVERY_FAILURE_METRIC",
    "DELIVER_SPAN",
    "DROPPED_EVENT_METRIC",
    "OUTCOME_DISCONNECTED",
    "OUTCOME_TIMEOUT",
    "QUEUE_TO_DELIVERY_METRIC",
    "RESTART_METRIC",
    "AnnouncementObserver",
    "NullAnnouncementObserver",
]

#: Span covering the wait for the next feed event; idle time is included.
CONSUME_SPAN = "announcement.consume"

#: Span covering the room snapshot and the per-recipient sends of one event.
DELIVER_SPAN = "announcement.deliver"

#: Counter for expected recipient failures, labelled by ``outcome``.
DELIVERY_FAILURE_METRIC = "announcement.delivery.failures"

#: Counter for announcements abandoned by an unexpected failure.
DROPPED_EVENT_METRIC = "announcement.events.dropped"

#: Counter for restarts of the consuming loop.
RESTART_METRIC = "announcement.worker.restarts"

#: Distribution of enqueue-to-completion durations for dequeued announcements.
QUEUE_TO_DELIVERY_METRIC = "announcement.queue_to_delivery"

#: Bounded outcome label for a recipient that had disconnected.
OUTCOME_DISCONNECTED = "disconnected"

#: Bounded outcome label for a recipient that exceeded the send deadline.
OUTCOME_TIMEOUT = "timeout"


class AnnouncementObserver(typ.Protocol):
    """Telemetry sink called by the announcement worker.

    Implementations may forward these calls to a metrics client or tracer.
    ``span`` receives one of the fixed operation names defined in this module.
    ``record_delivery_failure`` receives a fixed outcome label and a recipient
    count; ``record_dropped_event`` and ``record_restart`` count the worker's
    recovery events. No observation includes a payload, workspace identifier,
    connection identifier, or exception value.

    The worker treats every observer failure as telemetry-only: an ``Exception``
    raised by any method is logged at DEBUG and never interrupts delivery or
    supervision, while ``BaseException`` subclasses propagate. The clock used
    for queue-to-delivery durations is a separate fallible dependency: a clock
    exception is logged at DEBUG and yields no duration, and is never counted
    as a delivery failure or a dropped event.
    """

    # pylint: disable=unnecessary-ellipsis  # protocol methods are declarations

    def span(self, operation: str, /) -> contextlib.AbstractContextManager[None]:
        """Measure one bounded operation for the lifetime of the context."""
        ...

    def record_delivery_failure(self, outcome: str, count: int, /) -> None:
        """Count ``count`` recipient failures with a bounded ``outcome``."""
        ...

    def record_dropped_event(self) -> None:
        """Count one announcement dropped by an unexpected failure."""
        ...

    def record_restart(self) -> None:
        """Count one restart of the consuming loop."""
        ...

    def record_queue_to_delivery(self, seconds: float, /) -> None:
        """Record the enqueue-to-completion duration of one announcement."""
        ...


class NullAnnouncementObserver:
    """Observer that discards every observation."""

    @staticmethod
    def span(operation: str, /) -> contextlib.AbstractContextManager[None]:
        """Return a context manager that does nothing."""
        del operation
        return contextlib.nullcontext()

    @staticmethod
    def record_delivery_failure(outcome: str, count: int, /) -> None:
        """Discard a delivery-failure count."""
        del outcome, count

    @staticmethod
    def record_dropped_event() -> None:
        """Discard a dropped-event count."""

    @staticmethod
    def record_restart() -> None:
        """Discard a restart count."""

    @staticmethod
    def record_queue_to_delivery(seconds: float, /) -> None:
        """Discard an enqueue-to-delivery duration."""
        del seconds
