"""WebSocket resource handling and message dispatching functionality.

This module provides the :class:`WebSocketResource` base class used to
implement WebSocket handlers. Subclasses may optionally define a
``schema`` attribute referencing a :func:`typing.Union` of
``msgspec.Struct`` types. When present, incoming messages are decoded
according to this tagged union and dispatched based on the message tag,
enabling high-performance, schema-driven routing without extra
boilerplate.
"""

from __future__ import annotations

import asyncio
import collections.abc as cabc
import functools
import inspect
import types  # ruff: ignore[typing-only-standard-library-import] - get_type_hints() needs it
import typing as typ
from contextlib import asynccontextmanager, suppress

if typ.TYPE_CHECKING:  # pragma: no cover - imported for type hints
    import re

    import falcon

    from .lifecycle import AcceptOptions
    from .protocols import WebSocketLike

from ._session import SessionPhase
from .dispatcher import dispatch
from .exceptions import ReservedHandlerRegistrationError
from .handlers import (
    Handler,
    HandlerInfo,
    _HandlesMessageDescriptor,
    handler_qualname,
    is_lifecycle_callback,
)
from .hooks import HookCollection, HookManager
from .schema import populate_struct_handlers, validate_schema_types


class WebSocketResource:
    """Base class for WebSocket handlers.

    Subclasses may optionally define a :attr:`schema` attribute referencing a
    :func:`typing.Union` of :class:`msgspec.Struct` types. When provided,
    incoming messages are decoded using this tagged union and dispatched based
    on the message tag. This enables high-performance, schema-driven routing
    without additional boilerplate.

    Message handlers are either registered explicitly with
    :func:`~falcon_pachinko.handles_message` or discovered by naming
    convention. In both cases the lifecycle callbacks ``on_connect``,
    ``on_session_start``, ``on_disconnect`` and ``on_unhandled`` are reserved:
    peer tags can never select them, and registering one as a message handler raises
    :class:`~falcon_pachinko.exceptions.ReservedHandlerRegistrationError`.
    """

    handlers: typ.ClassVar[dict[str, HandlerInfo]]
    _struct_handlers: typ.ClassVar[dict[type, HandlerInfo]] = {}
    #: Attribute names the conventional dispatcher may resolve. Built once per
    #: class by :meth:`_init_conventional_handler_names`; the base class lists
    #: nothing, so ``WebSocketResource`` itself never resolves a peer tag.
    _conventional_handler_names: typ.ClassVar[frozenset[str]] = frozenset()
    schema: type | types.UnionType | None = None
    hooks: typ.ClassVar[HookCollection] = HookCollection()
    _hook_manager: HookManager | None

    def bind_hook_manager(self, manager: HookManager) -> None:
        """Associate ``manager`` with this resource instance."""
        self._hook_manager = manager

    @property
    def has_router_session(self) -> bool:
        """Whether the router still owns this resource's session state."""
        manager = getattr(self, "_hook_manager", None)
        session = manager.session if manager is not None else None
        return session is not None and session.phase is not SessionPhase.CLOSED

    def bind_default_hook_manager(self) -> HookManager:
        """Bind a standalone manager for direct resource usage."""
        manager = HookManager(global_hooks=HookCollection(), resources=(self,))
        self.bind_hook_manager(manager)
        return manager

    def _require_hook_manager(self) -> HookManager:
        """Return the bound manager or raise a configuration error."""
        manager = getattr(self, "_hook_manager", None)
        if manager is None:
            msg = (
                "HookManager is not bound to this resource. Use "
                "bind_hook_manager() after instantiation or dispatch via a "
                "WebSocketRouter."
            )
            raise RuntimeError(msg)
        return manager

    def add_subroute(
        self,
        path: str,
        resource: type[WebSocketResource] | cabc.Callable[..., WebSocketResource],
        *,
        args: tuple[typ.Any, ...] = (),
        kwargs: dict[str, typ.Any] | None = None,
    ) -> None:
        """Register ``resource`` to handle a nested ``path``.

        This method mutates the instance's ``_subroutes`` list. Resource
        instances are expected to be per-connection objects and must not be
        shared across threads.

        Raises
        ------
        TypeError
            If ``resource`` is not callable.
        ValueError
            If ``path`` compiles to a pattern already registered on this
            resource.
        """
        if kwargs is None:
            kwargs = {}
        if not callable(resource):
            msg = "resource must be callable"
            raise TypeError(msg)

        from ._route_support import _canonical_path
        from ._uri_template import _compile_prefix_template

        canonical = _canonical_path(path)
        pattern = _compile_prefix_template(canonical)
        factory = functools.partial(resource, *args, **kwargs)

        subroutes: list[tuple[re.Pattern[str], cabc.Callable[..., WebSocketResource]]]
        subroutes = getattr(self, "_subroutes", [])
        for existing, _ in subroutes:
            if existing.pattern == pattern.pattern:
                msg = f"subroute path {path!r} already registered"
                raise ValueError(msg)

        subroutes.append((pattern, factory))
        self._subroutes = subroutes

    def get_child_context(self) -> dict[str, object]:  # ruff: ignore[no-self-use] - overridable hook
        """Return kwargs to be forwarded to the next child resource.

        Override this hook to explicitly share context or dependencies with a
        nested resource. The returned mapping is applied to the child's
        constructor. If ``state`` is included, its value will replace the
        connection-scoped ``state`` passed to the child; otherwise, the parent
        state is propagated automatically.

        Returns
        -------
        dict[str, object]
            Keyword arguments for the child resource's constructor. Empty by
            default.
        """
        return {}

    @property
    def state(self) -> cabc.MutableMapping[str, typ.Any]:
        """Per-connection state mapping."""
        if not hasattr(self, "_state"):
            self._state = {}
        return self._state

    @state.setter
    def state(self, mapping: cabc.MutableMapping[str, typ.Any]) -> None:
        """Replace the state, rejecting values that are not MutableMappings."""
        # Probing for __getitem__/__setitem__/__iter__ admitted any subscriptable
        # iterable: a list satisfies all three and was silently accepted as
        # state. MutableMapping registers only genuine mappings.
        if not isinstance(mapping, cabc.MutableMapping):
            msg = f"state must be a MutableMapping, got {type(mapping).__name__}"
            raise TypeError(msg)
        self._state = mapping

    def __init_subclass__(cls, **kwargs: object) -> None:
        """Initialize subclass handler mappings."""
        super().__init_subclass__(**kwargs)
        existing = getattr(cls, "handlers", {})
        handlers = cls._collect_base_handlers()
        handlers.update(existing)
        cls._apply_overrides(handlers)
        cls._validate_handler_registry(handlers)
        cls.handlers = handlers
        cls._init_schema_registry()
        cls._init_conventional_handler_names()

        # Locate the nearest ancestor with a hook registry so that subclasses
        # observe later parent registrations without sharing mutable state.
        parent_hooks = None
        for base in cls.__mro__[1:]:
            candidate = getattr(base, "hooks", None)
            if isinstance(candidate, HookCollection):
                parent_hooks = candidate
                break

        cls.hooks = HookCollection.inherit(parent_hooks)

    @classmethod
    def _collect_base_handlers(cls) -> dict[str, HandlerInfo]:
        """Merge the handler registries of every base class in MRO order."""
        combined: dict[str, HandlerInfo] = {}
        for base in cls.__mro__[1:]:
            base_handlers = getattr(base, "handlers", None)
            if base_handlers:
                combined.update(base_handlers)
        return combined

    @classmethod
    def _apply_overrides(cls, handlers: dict[str, HandlerInfo]) -> None:
        """Point inherited handlers at this class's overriding coroutine methods."""
        shadowed = {
            name
            for name, obj in cls.__dict__.items()
            if not isinstance(obj, _HandlesMessageDescriptor)
            and inspect.iscoroutinefunction(obj)
        }
        for msg_type, info in list(handlers.items()):
            handler_name = getattr(info.handler, "__name__", None)
            if handler_name and handler_name in shadowed:
                handlers[msg_type] = HandlerInfo(
                    cls.__dict__[handler_name], info.payload_type, info.strict
                )

    @classmethod
    def _init_conventional_handler_names(cls) -> None:
        """Record the ``on_*`` names the conventional dispatcher may resolve.

        The set is fixed when the class is created so that dispatch never
        consults an attribute the class did not intend to expose. Resolution
        walks the MRO, so inheritance is honoured.

        ``getattr_static`` is used rather than ``getattr`` so that a
        descriptor an application happens to name ``on_*`` cannot run, or
        raise, while a resource class is being created. It returns the raw
        attribute, so only a plain coroutine function is admitted:
        ``@staticmethod`` and ``@classmethod`` return the descriptor object
        rather than the function, and both fail the coroutine test. That is
        deliberate: a ``staticmethod`` has no ``self``, so the dispatcher
        cannot pass the resource the registered handler signature promises,
        and a ``classmethod`` receives the class in that position. Both
        shapes are rejected here rather than failing at call time.

        ``functools.partialmethod`` is excluded explicitly. From Python 3.13
        the coroutine test unwraps it, so the raw descriptor would satisfy
        the test while class access yields a generated wrapper rather than
        the function recorded here — admission would then vary with the
        interpreter version. Keeping the family out makes the allowlist
        identical on every supported runtime. The predicate still unwraps it
        for the reserved-name check, so a lifecycle callback cannot hide
        behind one.
        """
        names = {
            name
            for name in dir(cls)
            if name.startswith("on_")
            and not isinstance(
                member := inspect.getattr_static(cls, name, None),
                functools.partialmethod,
            )
            and inspect.iscoroutinefunction(member)
            and not is_lifecycle_callback(cls, member)
        }
        cls._conventional_handler_names = frozenset(names)

    @classmethod
    def _validate_handler_registry(cls, handlers: dict[str, HandlerInfo]) -> None:
        """Reject registered handlers that implement a lifecycle callback."""
        for message_type, info in handlers.items():
            if is_lifecycle_callback(cls, info.handler):
                raise ReservedHandlerRegistrationError(
                    message_type, handler_qualname(info.handler)
                )

    @classmethod
    def _init_schema_registry(cls) -> None:
        """Validate the class's schema union and index its message structs."""
        cls._struct_handlers = {}
        schema = getattr(cls, "schema", None)
        if schema is None:
            return
        validate_schema_types(schema)
        cls._struct_handlers = populate_struct_handlers(cls)

    async def on_connect(  # ruff: ignore[no-self-use] - overridable hook; subclasses use ``self``
        self, req: falcon.Request, ws: WebSocketLike, **params: object
    ) -> bool | AcceptOptions:
        """Decide whether the router should accept the WebSocket connection.

        This runs before the router accepts the handshake, so it is the place
        to inspect request metadata or reject the connection. Return ``True``
        to accept with defaults, ``AcceptOptions`` to select a subprotocol or
        response headers, or a falsey value to reject. The ``after_connect``
        hooks observe the result before the router performs acceptance.

        Calling ``ws.accept()`` remains temporarily supported for migration,
        but emits a deprecation warning. Use the return value to keep the
        router as the sole acceptance owner.

        Parameters
        ----------
        req : falcon.Request
            The incoming HTTP request associated with the WebSocket handshake
        ws : WebSocketLike
            The WebSocket connection object
        **params : object
            Additional parameters relevant to the connection

        Returns
        -------
        bool or AcceptOptions
            A falsey value rejects; ``True`` accepts with defaults; an
            ``AcceptOptions`` value supplies the subprotocol and response
            headers.
        """
        return True

    async def on_session_start(self, ws: WebSocketLike) -> None:
        """Run application work after acceptance and before frame reception.

        Use this hook for active-session operations such as sending a ready
        frame or registering the connection with a manager. The router invokes
        it after the handshake succeeds and before its receive loop starts.
        The automatic ``receive_loop=False`` path also runs it before handing
        later receives and cleanup to the application. Manual calls to
        ``WebSocketRouter.negotiate()`` return before this callback; the caller
        decides whether to start the session through ``WebSocketSession.run()``.
        Exceptions close the accepted session with code 1011 and still run
        router cleanup.

        Parameters
        ----------
        ws : WebSocketLike
            The accepted, lifecycle-guarded WebSocket.
        """

    async def on_disconnect(self, ws: WebSocketLike, close_code: int) -> None:
        """Handle cleanup for a router-owned WebSocket session.

        The router attempts this callback once for every accepted session it
        owns through cleanup, after the ``before_disconnect`` hooks. A
        successful automatic ``receive_loop=False`` handoff transfers later
        cleanup to the application, so the router does not invoke this callback
        after that handoff. Router-owned cleanup includes failures when
        ``on_session_start`` or message handling fails. A peer close code is
        passed through, or 1006 when the peer code is unavailable. Cancellation
        before disconnect cleanup starts selects 1001 and attempts a best-effort
        close on the accepted transport, then passes 1001 here.
        Unexpected receive or handler failures close with 1011 and pass 1011
        here. These failures propagate after cleanup.

        Rejected connections and failed ``on_connect`` calls do not invoke this
        method. Cancellation inside this callback does not cause a second
        callback attempt.

        Parameters
        ----------
        ws : WebSocketLike
            The WebSocket connection instance
        close_code : int
            The reported close code when available, or the effective fallback
            code for transport loss, cancellation, or an unexpected failure
        """

    async def on_unhandled(self, ws: WebSocketLike, message: str | bytes) -> None:
        """Handle incoming messages that don't match any handler.

        This method acts as a catch-all for messages that fail decoding or do
        not map to a registered handler. Override it to implement custom
        fallback behaviour for such cases.

        Parameters
        ----------
        ws : WebSocketLike
            The WebSocket connection instance
        message : str or bytes
            The raw message received
        """

    @classmethod
    def add_handler(
        cls,
        message_type: str,
        handler: Handler,
        *,
        payload_type: type | None = None,
        strict: bool = True,
    ) -> None:
        """Register ``handler`` for ``message_type``.

        Raises
        ------
        ReservedHandlerRegistrationError
            If ``handler`` implements a reserved lifecycle callback. A
            lifecycle callback is reachable through the connection lifecycle
            only, so a peer tag must never be able to invoke one.
        """
        if is_lifecycle_callback(cls, handler):
            raise ReservedHandlerRegistrationError(
                message_type, handler_qualname(handler)
            )
        cls.handlers[message_type] = HandlerInfo(handler, payload_type, strict)

    async def dispatch(self, ws: WebSocketLike, raw: str | bytes) -> None:
        """Decode ``raw`` and route it to the appropriate handler."""
        manager = self._require_hook_manager()
        if not manager.can_receive(ws):
            return
        async with _receive_hooks(manager, self, ws=ws, raw=raw) as should_dispatch:
            if not should_dispatch:
                return
            await dispatch(self, ws, raw)


@asynccontextmanager
async def _receive_hooks(
    manager: HookManager,
    target: WebSocketResource,
    *,
    ws: WebSocketLike,
    raw: str | bytes,
) -> cabc.AsyncGenerator[bool, None]:
    """Balance before/after receive hooks while guarding original errors."""
    context = await manager.notify_before_receive(target, ws=ws, raw=raw)
    should_dispatch = manager.can_receive(ws)
    try:
        yield should_dispatch
    except asyncio.CancelledError:
        raise
    except Exception as exc:
        context.error = exc
        if manager.can_receive(ws):
            with suppress(Exception):
                await manager.notify_after_receive(context)
        raise
    if manager.can_receive(ws):
        await manager.notify_after_receive(context)
