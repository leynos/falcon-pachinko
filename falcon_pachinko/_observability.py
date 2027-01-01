"""Optional, bounded DEBUG observations for application telemetry handlers."""

from __future__ import annotations

import asyncio
import contextlib
import dataclasses as dc
import time
import typing as typ

from .diagnostics import _type_name
from .observability import LifecycleObservationEvent, LifecycleSpanResult

if typ.TYPE_CHECKING:
    import collections.abc as cabc
    import logging

    from .observability import (
        LifecycleCloseCodeCategory,
        LifecycleFailureCategory,
        LifecycleObserver,
        LifecycleOperation,
        LifecycleOutcome,
        LifecycleSpan,
        LifecycleSpanName,
    )

_OPERATIONS = frozenset({
    "subscribe",
    "unsubscribe",
    "refresh",
    "release",
    "publish",
    "decode",
    "deliver",
    "dispatch",
    "listen",
    "receive",
    "disconnect",
    "session",
    "renew_membership",
    "run",
})


@dc.dataclass(slots=True)
class _LogOperationObservation:
    """Allow best-effort operations to report failures returned as values."""

    outcome: str = "succeeded"
    exception_type: str | None = None

    def record_failure(self, error: BaseException) -> None:
        """Retain safe metadata without retaining the exception itself."""
        if self.outcome == "cancelled":
            return
        self.outcome = (
            "cancelled" if isinstance(error, asyncio.CancelledError) else "failed"
        )
        self.exception_type = _type_name(error)


@contextlib.contextmanager
def _observe_operation(
    logger: logging.Logger, operation: str, *, emit_success: bool = True
) -> cabc.Generator[_LogOperationObservation, None, None]:
    """Describe an operation without retaining application values.

    Handlers may convert these DEBUG records into application metrics or spans.
    ``emit_success=False`` omits normal per-frame events. Exception metadata
    contains only a bounded type name; cancellation and failures propagate.

    Yields
    ------
    _LogOperationObservation
        Completion state for failures returned rather than raised.
    """
    operation = operation if operation in _OPERATIONS else "other"
    started = time.monotonic()
    if emit_success:
        logger.debug(
            "Operation observation",
            extra={
                "operation": operation,
                "outcome": "started",
                "duration_seconds": 0.0,
                "exception_type": None,
            },
        )
    observation = _LogOperationObservation()
    try:
        yield observation
    except BaseException as error:
        # Observe cancellation too, preserving the exact exception and policy.
        observation.record_failure(error)
        raise
    finally:
        if emit_success or observation.outcome != "succeeded":
            logger.debug(
                "Operation observation",
                extra={
                    "operation": operation,
                    "outcome": observation.outcome,
                    "duration_seconds": max(0.0, time.monotonic() - started),
                    "exception_type": observation.exception_type,
                },
            )


@dc.dataclass(slots=True)
class _LifecycleObservation:
    """Accumulate only fixed lifecycle categories until an operation completes."""

    outcome: LifecycleOutcome = "succeeded"
    failure_category: LifecycleFailureCategory = "none"
    close_code_category: LifecycleCloseCodeCategory = "unknown"
    started: float = dc.field(default=0.0, repr=False)

    def reject(self) -> None:
        """Distinguish an ordinary pre-accept decision from a failure."""
        self.outcome = "rejected"

    def record_failure(
        self, error: BaseException, category: LifecycleFailureCategory
    ) -> None:
        """Classify failures without retaining exception types or values."""
        if isinstance(error, asyncio.CancelledError):
            self.outcome = "cancelled"
            self.failure_category = "cancelled"
        elif self.outcome != "cancelled":
            self.outcome = "failed"
            self.failure_category = category

    def set_close_code(self, code: int | None) -> None:
        """Map raw close codes into the fixed metric category vocabulary."""
        self.close_code_category = _close_code_category(code)


@dc.dataclass(frozen=True, slots=True)
class _LifecycleOptions:
    """Keep optional host adapters and operation classification together."""

    span_name: LifecycleSpanName | None = None
    failure_category: LifecycleFailureCategory = "other"
    monotonic_clock: cabc.Callable[[], float] | None = None


def _record_lifecycle_exception(
    observation: _LifecycleObservation,
    error: BaseException,
    failure_category: LifecycleFailureCategory,
) -> None:
    """Record a propagated error without replacing an earlier failure."""
    if isinstance(error, asyncio.CancelledError) or observation.outcome == "succeeded":
        observation.record_failure(error, failure_category)


def _record_lifecycle_operation(
    observer: LifecycleObserver,
    observation: _LifecycleObservation,
    operation: LifecycleOperation,
    clock: cabc.Callable[[], float],
) -> None:
    """Send one bounded duration event while isolating the host adapter."""
    event = LifecycleObservationEvent(
        operation=operation,
        outcome=observation.outcome,
        duration_seconds=max(0.0, clock() - observation.started),
        failure_category=observation.failure_category,
        close_code_category=observation.close_code_category,
    )
    with contextlib.suppress(Exception, asyncio.CancelledError):
        observer.record_operation(event)


def _finish_lifecycle_span(
    span: LifecycleSpan, observation: _LifecycleObservation
) -> None:
    """Finish one span without allowing host adapter failures to escape."""
    result = LifecycleSpanResult(
        outcome=observation.outcome,
        failure_category=observation.failure_category,
        close_code_category=observation.close_code_category,
    )
    with contextlib.suppress(Exception, asyncio.CancelledError):
        span.finish(result)


@contextlib.contextmanager
def _observe_lifecycle(
    observer: LifecycleObserver | None,
    operation: LifecycleOperation | None = None,
    *,
    options: _LifecycleOptions | None = None,
) -> cabc.Generator[_LifecycleObservation, None, None]:
    """Complete bounded metrics and spans without changing lifecycle policy.

    An absent observer makes no host callbacks or clock reads. Synchronous
    adapter failures are isolated from the operation, including an adapter
    that raises ``CancelledError`` rather than an ordinary exception.

    Yields
    ------
    _LifecycleObservation
        State used to report rejection, returned failures, and close codes.
    """
    observation = _LifecycleObservation()
    if observer is None:
        yield observation
        return

    options = _LifecycleOptions() if options is None else options
    clock = (
        time.monotonic if options.monotonic_clock is None else options.monotonic_clock
    )
    if operation is not None:
        observation.started = clock()
    span: LifecycleSpan | None = None
    if options.span_name is not None:
        with contextlib.suppress(Exception, asyncio.CancelledError):
            span = observer.start_span(options.span_name)
    try:
        yield observation
    except BaseException as error:
        _record_lifecycle_exception(observation, error, options.failure_category)
        raise
    finally:
        if operation is not None:
            _record_lifecycle_operation(observer, observation, operation, clock)
        if span is not None:
            _finish_lifecycle_span(span, observation)


def _close_code_category(code: int | None) -> LifecycleCloseCodeCategory:
    """Group standard and application close codes without unbounded labels."""
    category: LifecycleCloseCodeCategory = "other"
    match code:
        case None:
            category = "unknown"
        case 1000:
            category = "normal"
        case 1001:
            category = "going_away"
        case 1006 | 1015:
            category = "abnormal"
        case 1011 | 1012 | 1013 | 1014:
            category = "server_error"
        case 1002 | 1003 | 1007 | 1008 | 1009 | 1010:
            category = "protocol_error"
    return category
