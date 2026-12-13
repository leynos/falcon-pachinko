# Falcon-Pachinko User Guide

This guide explains how to build WebSocket applications with the composable
architecture introduced in Falcon-Pachinko. It focuses on the recommended
router/resource model, then dives into advanced patterns such as dependency
injection, shared state, custom connection manager backends, background
workers, and testing utilities.

## Installation

The distribution is named `falcon-pachinko`; Python code imports it as
`falcon_pachinko`. Install it with pip or add it to a uv-managed project:

```bash
python -m pip install --pre falcon-pachinko
uv add --prerelease allow falcon-pachinko
```

The current alpha is a pre-release. To install pre-releases, opt in explicitly
with `python -m pip install --pre falcon-pachinko` or
`uv add --prerelease allow falcon-pachinko`.

Install the `examples` extra for the example application's dependencies or the
`testing` extra for the package's testing utilities:

```bash
python -m pip install --pre 'falcon-pachinko[examples]'
python -m pip install --pre 'falcon-pachinko[testing]'
uv add --prerelease allow 'falcon-pachinko[examples]'
uv add --prerelease allow 'falcon-pachinko[testing]'
```

## Requirements

Falcon-Pachinko supports `falcon>=4,<4.5`. Falcon 4.5 is not yet supported
because the WebSocket adapter uses Falcon's private `_receive()` method. See the
[migration guide](migration-guide.md#what-changed) before upgrading an
existing installation.

## 1. Core Concepts

- **WebSocketRouter** – Mountable Falcon resource that owns route definitions
  and orchestrates instantiation.
- **WebSocketResource** – Per-connection handler exposing lifecycle hooks
  (`on_connect`, `on_session_start`, `on_disconnect`) and message handlers.
- **Composable hierarchy** – Resources can register child routes with
  `add_subroute`, passing context and shared state down the chain.
- **Schema-driven dispatch** – Define a `msgspec` tagged union `schema` and
  register handlers with `@handles_message("tag")` (preferred) or `on_tag`
  method names.
- **Connection manager** – `WebSocketConnectionManager` tracks active sockets,
  rooms, and supports pluggable backends.
- **Workers** – ASGI lifespan-friendly background tasks coordinated by
  `WorkerController`.

## 2. Quickstart (Composable Routing)

```python
"""Composable Falcon ASGI WebSocket chat quick-start.

Run this app with ``uvicorn quickstart:app``.
"""

import dataclasses as dc
import typing as typ

import falcon.asgi
import msgspec as ms

from falcon_pachinko import (
    WebSocketResource,
    WebSocketRouter,
    configure_raw_frame_media,
    handles_message,
)

if typ.TYPE_CHECKING:
    from falcon_pachinko.protocols import WebSocketLike


class ChatPayload(ms.Struct):
    """Typed message body for a chat message."""

    text: str


class ChatResource(WebSocketResource):
    async def on_connect(self, req, ws, room: str = "lobby") -> bool:
        self.state["room"] = room
        return True  # continue to message handling

    @handles_message("chat.message")
    async def handle_message(self, ws, payload: ChatPayload) -> None:
        # An omitted or null payload is rejected before this handler runs.
        await ws.send_media({"type": "echo", "text": payload.text})


@dc.dataclass(frozen=True, slots=True)
class _RouterRequest:
    """Present the mount template while delegating to Falcon's request."""

    request: falcon.asgi.Request
    path: str
    path_template: str
    uri_template: str

    def __getattr__(self, name: str) -> object:
        """Delegate access to the original Falcon request."""
        return getattr(self.request, name)


class RouterAdapter:
    """Route Falcon WebSocket connections to a mounted router.

    Parameters
    ----------
    router : WebSocketRouter
        Router that matches paths beneath its mount point.
    """

    def __init__(self, router: WebSocketRouter) -> None:
        """Retain the router for incoming connections."""
        self._router = router

    async def on_websocket(
        self,
        req: falcon.asgi.Request,
        ws: falcon.asgi.WebSocket,
        rest: str = "",
    ) -> None:
        """Forward one handshake using the router's mount template.

        Parameters
        ----------
        req : falcon.asgi.Request
            Falcon request for the incoming WebSocket handshake.
        ws : falcon.asgi.WebSocket
            Falcon WebSocket for the incoming connection.
        rest : str
            Path captured below the ``/ws`` route prefix.
        """
        await self._router.on_websocket(
            _RouterRequest(
                request=req,
                path=req.path,
                path_template="/ws",
                uri_template="/ws",
            ),
            typ.cast("WebSocketLike", ws),
        )


app = falcon.asgi.App()
configure_raw_frame_media(app)
router = WebSocketRouter(receive_loop=True)
router.add_route("/chat/{room}", ChatResource)
router.add_route("/", ChatResource)
router.mount("/ws")
app.add_route("/ws", RouterAdapter(router))
app.add_route("/ws/{rest:path}", RouterAdapter(router))
```

- The router is mounted once (`router.mount("/ws")`). The example registers a
  `RouterAdapter` at `/ws` and `/ws/{rest:path}` so it receives both the exact
  prefix and descendant paths; the router matches using the concrete request
  path.
- `on_connect` runs before router acceptance. Return `True` to ask the router
  to accept, or return a falsey value to reject the connection.
- Each connection receives a **fresh resource instance** and a **shared state
  proxy** scoped to that connection.
- With `receive_loop=True` (the default), the router accepts approved
  connections, runs `on_session_start()`, then receives and dispatches frames
  sequentially until the session ends.
- Pass `receive_loop=False` explicitly to return after acceptance and leave
  receives and cleanup to the application.
- When `payload` is present and valid, the `ChatPayload` annotation makes the
  router pass a `ChatPayload` instance to the handler. An omitted or JSON
  `null` payload is rejected before the handler runs, so no frame is sent and
  the connection stays usable.
- An unannotated handler receives the decoded JSON value directly, such as a
  `dict` for an object, a list for an array, or `None` when the payload is
  absent.

Save the Python snippet as `quickstart.py`. An ASGI server is required to serve
the WebSocket connection; Uvicorn is included in the `examples` extra or the
`dev` dependency group.

```sh
uvicorn quickstart:app
```

### The `add_route` signature

```python
def add_route(
    self,
    path: str,
    resource: type[WebSocketResource] | cabc.Callable[..., WebSocketResource],
    *init_args: object,
    **init_kwargs: object,
) -> None: ...
```

- `*init_args` and `**init_kwargs` are stored and passed to `resource` when a
  connection instantiates it, alongside the path parameters. Example passing
  both a positional and a keyword initializer argument:

  ```python
  router.add_route("/rooms/{room}", ChatResource, "lobby", history_size=100)
  ```

- `name` is reserved for naming the route itself and is never forwarded to
  the resource initializer.
- `resource` accepts any callable returning a `WebSocketResource`, not only a
  class, so a `functools.partial` factory covers a resource whose own
  initializer needs a parameter called `name`:

  ```python
  router.add_route("/p", functools.partial(MyResource, name="x"), name="route")
  ```

### Route template syntax

Route templates match their literal text exactly. Regular-expression
metacharacters such as `.`, `+`, brackets, and parentheses have no special
meaning in a route. A parameter written as `{name}` captures one or more
non-`/` characters; parameter names must be valid Python identifiers. A path
segment may contain one parameter or an adjacent pair at its end. Other
multiple-parameter layouts are rejected to bound regex matching work.

Braces are reserved for parameters. Empty, unmatched, nested, or doubled
braces, invalid names, duplicate parameter names, and ambiguous multiple-
parameter layouts raise `ValueError` during route or subroute registration. A
conflict between a mount-prefix parameter and a route parameter raises
`ValueError` when the router is mounted. Full routes and nested subroutes are
checked in registration order, so the first matching registration selects the
resource and its hooks.

## 3. Resource Lifecycle & State

- `on_connect(req, ws, **params) -> bool | AcceptOptions`
  - Inspect request metadata and seed `self.state`. Return a falsey value to
    reject, `True` to accept with defaults, or `AcceptOptions` to select a
    subprotocol and response headers. The router accepts after `after_connect`
    hooks complete. Calling `ws.accept()` in this hook remains temporarily
    supported for migration but emits a deprecation warning and accepts before
    `after_connect` runs.
- `on_session_start(ws) -> None`
  - Runs after successful acceptance and before frame reception on the normal
    router path. With `receive_loop=False`, it runs before the router hands
    later receives and cleanup to the application. Failure closes the accepted
    connection and still runs router cleanup.
- `on_disconnect(ws, close_code) -> None`
  - The router runs `before_disconnect` hooks then attempts this callback once
    for each accepted session it owns through cleanup, including
    `on_session_start()` or handler failures. After a successful automatic
    `receive_loop=False` handoff, the application owns cleanup and the router
    does not call this callback. Peer close codes pass through; a missing code
    uses `1006`.
    Cancellation preserves an already selected close code; otherwise it uses
    `1001`, attempts to close the accepted transport, and propagates
    `CancelledError`. Unexpected receive or handler failures
    close with `1011` before the original error propagates. Rejected connections
    and failed `on_connect()` calls do not run disconnect cleanup.
- Session data operations require an accepted WebSocket. Calling operations
  such as `send_media()`, `send_text()`, `send_bytes()`, `send_json()`,
  `receive_media()`, `receive_text()`, `receive_bytes()` or `receive_json()`
  before acceptance raises `LifecycleError`. Put active-session I/O in
  `on_session_start()` or perform it after `WebSocketSession.run()` starts.
- For manual negotiation, call `await router.negotiate(req, ws)`. It returns
  `None` when the selected resource rejects, or an accepted `WebSocketSession`
  that has not run `on_session_start()`, regardless of the router's
  `receive_loop` setting. Call `await session.run()` to run startup and use the
  router's ordered receive loop. Manual dispatch leaves startup, reception, and
  cleanup to the caller; `await session.aclose()` provides router cleanup when
  the caller chooses to use it. If `run()` is active in another task,
  `aclose()` waits without a timeout; cancel and await that task to bound
  shutdown.

For an attached router, `attach()` installs pass-through TEXT and BINARY
deserializers in the application's shared `ws_options.media_handlers` mapping.
For a manually mounted router, call `configure_raw_frame_media(app)` before
Falcon constructs WebSockets. Both configure all WebSocket routes on the app,
warn when replacing customized inbound handlers, and preserve the configured
outgoing serializers. Falcon's default handlers decode input when neither entry
point has enabled raw-frame handling.

- `self.state`
  - Dict-like proxy shared across all resources in the same connection chain.
  - Override via `get_child_context()` to supply a custom state store (e.g.,
    Redis-backed proxy).

Native Falcon sockets passed to lifecycle hooks, message hooks, and handlers
such as `on_unhandled` use a forwarding adapter that implements
`WebSocketLike`. Other transports are not wrapped by that adapter. This means
`isinstance(ws, falcon.asgi.WebSocket)` is false; attributes the adapter does
not define are forwarded to Falcon's socket. The lifecycle guard records
acceptance for injected transports from their exposed state or a completed
`accept()` call. With `receive_loop=False`, the application receives the
guarded socket during `on_session_start()` and owns later reception and cleanup
after setup succeeds; the router does not call `on_disconnect()` after handoff.

The effective close code passed to `on_disconnect` follows this table:

| Session ending                             | Code passed to `on_disconnect`                                               |
| ------------------------------------------ | ---------------------------------------------------------------------------- |
| Client sends a close frame                 | Falcon's code; `1006` if unavailable                                         |
| Handler or server calls `close(code)`      | Requested code; `1000` if omitted; reported code or `1006` if already closed |
| Transport loss without a close frame       | `1006`                                                                       |
| Task cancellation without a reported code  | `1001`; close attempted if transport is open                                 |
| Approval without completed acceptance      | `1000`; close attempted when possible; no `on_disconnect` callback           |
| Failure after acceptance on an open socket | `1011`; close attempted                                                      |
| Handler failure after code-less loss       | `1006`; transport is already closed                                          |

When cancellation ends the session, a close code already selected or reported
by the handler, server or transport takes precedence. Otherwise, the router
selects `1001` and attempts a best-effort close if the accepted transport
remains open. If caller cancellation arrives during peer-close cleanup, the
shielded cleanup keeps the selected peer code and does not restart either
cleanup stage.

Before awaiting a close on an open transport, the adapter records the requested
code (`1000` when omitted). This keeps a concurrent receive from replacing the
server's selected code with the peer's close-handshake response. A failed close
rolls back that provisional code unless the transport reports a completed
close. If the transport was already closed before the attempt, its reported
code is used, with `1006` when none is available. An approved connection whose
transport never completes acceptance attempts a code-`1000` handshake close
when possible and does not call `on_disconnect()`. A previously reported socket
close code is retained if the handler then fails. If the transport is already
closed without a code, cleanup uses `1006` and does not try to close it again.
The router runs `before_disconnect` before the callback and guards both against
later receive dispatch. Cleanup runs in a shielded task and has no timeout, so
`on_disconnect` must terminate. A lone failure propagates unchanged; multiple
ordinary failures form a primary-first `ExceptionGroup`. Cancellation remains a
bare `CancelledError`, and cleanup errors suppressed by cancellation are sent
to the event loop's exception handler.

`resource.has_router_session` is true while the router owns lifecycle work,
including connection setup. Use it to leave accepted-session membership removal
to `on_disconnect`; it does not itself establish the cleanup promise. That
promise begins only after transport acceptance completes.

### Optional lifecycle metrics and tracing

Assign an application-owned `LifecycleObserver` to `router.lifecycle_observer`
before serving requests. Its synchronous `start_span()` and
`record_operation()` callbacks adapt the router to the host's metrics and
tracing system. The default is `None`, and Falcon-Pachinko requires no
telemetry SDK or exporter.

The observer receives immutable `LifecycleObservationEvent` values for the six
operations `negotiation`, `acceptance`, `session_start`, `receive_termination`,
`finalization`, and `cleanup`. Each event has an outcome, nonnegative duration,
failure category, and close-code category. Spans use the fixed names
`falcon_pachinko.websocket.negotiation`, `falcon_pachinko.websocket.session`,
and `falcon_pachinko.websocket.finalization`, with immutable
`LifecycleSpanResult` values. Categories are bounded; raw close codes,
application data, and exception values are not labels. Callback failures are
isolated from session behaviour. Configure the router's guarded
`monotonic_clock` through `configure_session_instrumentation()` to use the same
clock for lifecycle durations. See `falcon_pachinko.observability` for the
protocol and event types.

### Optional session instrumentation

Applications may configure a synchronous `SessionInstrumentation` adapter on a
router before its first routed connection:

```python
router.configure_session_instrumentation(
    instrumentation,
    monotonic_clock=clock,
)
```

The protocol and its closed dimension enums are in
`falcon_pachinko.observability`.

The default is a no-op. Falcon-Pachinko does not require a metrics or tracing
SDK, install a global provider, own exporters, or change `WebSocketRouter`'s
constructor. The host owns the adapter and its shutdown. Its callbacks run on
the event-loop thread, so they must be non-blocking. Exporters should use
bounded queues and drop or aggregate when full. The optional `monotonic_clock`
supplies the same clock to lifecycle DEBUG observations and duration
measurements. If it raises after a successful read, the router reuses the last
reading until the host clock recovers. If the first read fails, the router uses
`time.monotonic` for its lifetime, so timing never switches between clock
epochs. A clock failure cannot bypass disconnect cleanup or change session
failure precedence. Keep this callback synchronous and non-blocking too.

The adapter receives two counters and two duration measurements:

| Instrument                   | Counting and timing semantics                                                                                                                                                                                                                                                                                        |
| ---------------------------- | -------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `websocket.session.outcomes` | One increment for each selected resource's routed attempt. Outcomes include `rejected`, `failed`, `cancelled`, `completed` and `handed_off`. `handed_off` means setup succeeded and `receive_loop=False` returned receive and disconnect ownership to the application; it does not mean the WebSocket session ended. |
| `websocket.cleanup.failures` | One increment for each cleanup stage that raises. A best-effort close error is counted but remains suppressed, as before.                                                                                                                                                                                            |
| `websocket.session.duration` | One observation for an established session the router owns through cleanup. It starts before setup and ends after the cleanup task completes. Rejections, pre-establishment failures and setup-only handoffs have no session duration.                                                                               |
| `websocket.cleanup.duration` | One observation when the cleanup guard grants ownership. It covers the shielded close and disconnect hooks through the final `CLOSED` transition.                                                                                                                                                                    |

Each routed attempt has a `websocket.session` span. When cleanup runs, its
`websocket.cleanup` span is a child created inside the shielded cleanup task;
the active context is copied into that task. Spans end once on success,
failure, or cancellation. A setup-only span ends at handoff, and a rejected
attempt ends without a cleanup child.

Counters, measurements and spans receive only fixed `operation` (`session`,
`cleanup`), `outcome` (`started`, `completed`, `rejected`, `handed_off`,
`failed`, `cancelled`), `phase` (`connecting`, `established`, `disconnecting`,
`closed`), close-code category, and exception category enumerations. Close-code
categories are `normal`, `going_away`, `abnormal`, `protocol`,
`unsupported_data`, `policy`, `internal_error`, `application`, `other` and
`unknown`; raw close codes are not labels. Exception categories are `none`,
`cancellation`, `transport`, `ordinary`, `group` and `base`, without exposing
class names or values. The current enum sizes cap each instrument at 2,880
possible combinations, before excluding combinations that cannot occur.
Connection IDs, paths, payloads, exception values and tracebacks are never
instrumentation dimensions.

Ordinary adapter errors and callback-raised `CancelledError` are isolated from
session failure precedence, cleanup, and cancellation propagation. Existing
lifecycle DEBUG observations and loop exception-handler reports retain their
current contents. Instrumentation does not add another cleanup owner or change
connection-manager membership cleanup.

### Nested resources

```python
class Parent(WebSocketResource):
    def __init__(self):
        self.state["parent_ready"] = True
        self.add_subroute("child/{item}", Child)

    def get_child_context(self):
        return {"project": "acme"}  # merged into child kwargs


class Child(WebSocketResource):
    def __init__(self, project: str):
        self.project = project

    async def on_connect(self, req, ws, item: str) -> bool:
        self.state["child_item"] = item
        return False
```

- Path params flow into each resource; parent-provided context merges with
  params for the next child.
- State defaults to a shared proxy unless overridden in `get_child_context()`.

## 4. Schema-Driven Message Dispatch

```python
import msgspec
from falcon_pachinko import handles_message


class Message(msgspec.Struct, tag=True):
    type: str


class Join(Message, tag="join"):
    room: str


class ChatResource(WebSocketResource):
    schema = msgspec.defstruct(Join)  # tagged union

    @handles_message("join")
    async def on_join(self, ws, payload: Join):
        await ws.send_media({"type": "joined", "room": payload.room})
```

- Messages are decoded with `msgspec`.
- Registered `@handles_message` handlers match by payload type and take
  precedence over conventional handlers.
- Conventional handlers use `on_<snake_case(str(tag))>`:
  `tag="sendMessage"` maps to `on_send_message`, and `tag=1` maps to `on_1`.
- Messages without a matching handler fall back to
  `on_unhandled(self, ws, raw)`.
- A schema must use one kind of tag throughout: either all string tags or all
  integer tags. `msgspec` cannot decode a union that mixes them, so the
  combination is rejected with a `TypeError` when the resource class is
  defined. Note that `tag=True` asks `msgspec` to use the class name as the
  tag, which is a string.
- That check only covers the `schema` declared on the class. Assigning
  `resource.schema` afterwards bypasses it, so validation repeats on the first
  dispatch. A mixed-tag union, an untagged `Struct`, or an `array_like` member
  installed that way raises `TypeError` rather than reaching `on_unhandled`.
  The failure is deliberate: the schema is a configuration error, and routing
  it to `on_unhandled` would hide it behind a bad-frame fallback while leaving
  the broken schema in place. Fix the schema instead of handling the exception.
- Schema dispatch decodes the frame to a plain JSON object first, resolves the
  member from its tag, and validates that object before decoding the original
  frame into the Struct. That first decode reads JSON floats as
  `decimal.Decimal`, so an out-of-float-range literal does not fail before the
  member's declared type is applied. Decoding straight into the schema would let
  `msgspec` discard undeclared fields before the strict decision, so a strict
  handler would run on a message that violated its no-extra-fields contract.
  Converting the plain object instead would lose wire-level values such as
  integer mapping keys, `msgspec.Raw` JSON, and the declared field types, so a
  `Decimal` such as `1e400` that is outside the range of a binary float would
  not arrive exactly as sent. A `strict=False` handler decodes the original
  frame with lax coercion for the same reason, so those values survive
  alongside a coerced field. With default-strict validation, any undeclared
  top-level field sends the raw frame to `on_unhandled`.
- The allowed keys are the Struct's encoded wire names plus its tag field. A
  field declared with `rename="camel"` must arrive as `camelCase`; the Python
  attribute name is not a valid wire name.
- The unknown-field check is shallow. It covers only the top level of the
  message. Whether a nested Struct rejects its own extras is that Struct's
  `forbid_unknown_fields` decision, which `msgspec` enforces during conversion
  regardless of `strict`.
- The decorator supports `strict=False` to relax both the unknown-field check
  and `msgspec`'s type coercion. Undeclared top-level fields are ignored, and a
  value `msgspec` can coerce is accepted; the same frame under a default-strict
  handler falls back to `on_unhandled`. A Struct declared with
  `forbid_unknown_fields=True` still rejects extras, because `strict=False`
  relaxes the framework check and coercion, not the Struct's own declaration.
- Conventional `on_<tag>` handlers always use strict validation. Opting into
  `strict=False` requires the `@handles_message` decorator form.
- A schema member must be encoded as a JSON object. `array_like=True` Structs
  carry no keyed tag on the wire, so they cannot be resolved by tag and are
  rejected with a `TypeError` when the resource class is defined.
- The router dispatches frames sequentially on the accepted connection. It
  does not start a task per frame, so one handler completes before the next
  frame is dispatched. Returning normally from `on_unhandled` keeps the session
  open; application code can call `await ws.close(code=...)` when its policy
  requires closure.

For messages without a schema, the envelope's `payload` may be omitted or set
to JSON `null`; both decode to `None` and cannot be distinguished. A typed
handler validates either value against its annotation. Annotations that reject
`None` send both to `on_unhandled`; use `T | None` to accept a missing payload.
`T | None` and `typing.Any` accept both values as `None`. Parameter defaults
are never applied, and untyped handlers still receive `None`.

Strict validation in envelope mode compares the payload's keys the same way as
schema mode: the allowed set is the annotated Struct's encoded wire names plus
its tag field. A field declared with `rename="camel"` must therefore arrive as
`camelCase` in the envelope payload, and a tagged Struct's tag field is
accepted there even though it is not a declared field.

Until [#283](https://github.com/leynos/falcon-pachinko/issues/283) is fixed,
however, a non-null JSON object with a `msgspec.Struct | None` annotation can
raise `TypeError` under strict validation. As a workaround, use
`@handles_message("type", strict=False)` or register the handler on its
concrete resource class with
`MyResource.add_handler("type", handler, payload_type=T | None, strict=False)`,
where `MyResource` is the `WebSocketResource` subclass routed by the
application. This relaxes strict `msgspec.Struct` field checks and enables
non-strict conversions, so use it only when that trade-off is acceptable.

Falcon's default WebSocket media handlers may decode frames before
`receive_media()` returns them. Raw-frame media setup is required when dispatch
needs the exact TEXT or BINARY payload. When schema dispatch needs the original
TEXT or BINARY payload, configure the app before constructing WebSocket
connections. `router.attach()` does this automatically; use
`configure_raw_frame_media(app)` for manually mounted routers or other Falcon
WebSocket routes:

```python
from falcon_pachinko import configure_raw_frame_media

configure_raw_frame_media(app)
```

This is an app-wide setting, so it also affects ordinary Falcon WebSocket
routes in the same application. Both setup paths preserve incoming `str` and
`bytes` payloads while retaining the app's configured outgoing TEXT and BINARY
serializers. The standalone `RawTextMediaHandler` and `RawBinaryMediaHandler`
continue to encode JSON and MessagePack respectively when explicitly installed
as handlers.

The stable import path is `from falcon_pachinko.utils import ValidationError`.
It is the same class as `msgspec.ValidationError`, so existing
`except msgspec.ValidationError` handlers continue to work. The dispatcher
routes validation failures to `on_unhandled`; a `ValidationError` raised inside
a handler propagates.

### Reserved lifecycle names

A peer chooses the envelope `type`, so the set of method names the dispatcher
is willing to resolve from that choice is fixed when the resource class is
created. The `on_connect`, `on_session_start`, `on_disconnect` and
`on_unhandled` callbacks are driven by the connection lifecycle and are
**never** dispatchable. An alias such as `on_bye = on_disconnect`, and a copy
inherited from a parent resource, are excluded on the same terms. The same
applies to the coroutine behind a descriptor — `@classmethod`, `@staticmethod`,
`functools.partialmethod`, `functools.singledispatchmethod`,
`functools.cached_property` or `property` — when the same function is also
aliased under a neutral name, and to the bound method or generated wrapper that
reading such an entry through the class yields, which explicit registration
passes to `add_handler`.

A tag that normalizes to a reserved name — `disconnect`, `Disconnect` and
`DISCONNECT` all reduce to `on_disconnect` — cannot select the lifecycle
callback. The explicit registry is consulted first, by exact tag string; if it
holds no handler for that string, conventional lookup is refused because the
name is reserved, so the envelope reaches `on_unhandled(self, ws, raw)` with
the original frame. So `{"type": "disconnect", "payload": 1000}` cannot invoke
`on_disconnect` — and therefore cannot unregister a socket or release
connection-scoped state — while the transport is still connected. A misspelt
tag such as `dis_connect` is not a reserved name at all: it normalizes to
`on_dis_connect`, so it is unhandled only because no handler claims that
spelling.

Registration is closed on the same terms. Registering a lifecycle callback as a
message handler, whether by `@handles_message` or `add_handler`, raises
`ReservedHandlerRegistrationError`. The decorator refuses a reserved method
name as soon as it is applied, before it validates the handler's signature, so
the error names the reserved callback rather than reporting a shape problem. An
alias or an inherited copy cannot be judged until the class exists, so those
are refused when the class is created. The reserved *tag* string itself stays
legal: a distinct method may handle `"disconnect"` provided it is not the
lifecycle callback:

```python
class ChatResource(WebSocketResource):
    @handles_message("disconnect")
    async def handle_disconnect(
        self, ws, payload: object
    ) -> None: ...  # runs for {"type": "disconnect"}; on_disconnect does not

    async def on_disconnect(
        self, ws, close_code: int
    ) -> None: ...  # connection lifecycle only
```

Schema-backed dispatch restricts tags to declared `Struct` types, but a struct
may be tagged with a reserved name; the conventional fallback refuses it there
too, so an unregistered struct tagged `"disconnect"` falls back rather than
calling through.

### Diagnostic output and raw payloads

Framework-generated validation errors, logs, trace summaries and object
representations omit payload values by default. They may include bounded
structural metadata such as field or handler names, expected types, frame kind
and length, exception class, and lifecycle phase. This keeps a malformed
authentication frame from placing a token or other payload value in ordinary
diagnostic output.

The raw values remain available to explicitly registered application hooks and
handlers. For example, `HookContext.raw` and the `on_unhandled` fallback
argument retain the original frame. `TraceEvent.payload` retains the value
recorded by the trace; a JSON receive records the decoded object, not
necessarily the original frame. Treat raw access as a trusted boundary: the
framework cannot prevent application hook or handler code from explicitly
logging raw payloads, which can disclose secrets. Decoding bytes as UTF-8 does
not sanitize the resulting text.

For trusted local debugging, opt in to a bounded sample formatter:

```python
from falcon_pachinko import DiagnosticSanitizer

sanitizer = DiagnosticSanitizer(
    extra_sensitive_keys=frozenset({"session_id", "client_secret"})
)
sample = sanitizer.format_sample({"status": "rejected", "access_token": "local-token"})
```

The sanitizer traverses only exact built-in dictionaries, lists, tuples and
scalar types. Configure `max_depth`, `max_items`, `max_string_length`, and
`max_output_length` to bound samples. Integer magnitudes are also bounded. It
detects cycles and describes bytes without decoding them. Unsupported objects
are described by safe type name without their value; non-string or unusable
mapping keys are omitted. If a value cannot be inspected safely, it is omitted.
`format_sample()` also enforces a total output-length limit, while `sanitize()`
returns a bounded tree. If its complete JSON-serialized result would exceed
`max_output_length`, `sanitize()` returns the `<budget>` omission marker.
Sensitive-key matching normalizes case and common separators, then matches
configured fragments within the key. `DEFAULT_SENSITIVE_KEYS` provides common
credential names, and `extra_sensitive_keys` extends that set. Redaction is a
defence-in-depth aid: applications may use unfamiliar names or positional
values, so omission remains the default security boundary.

## 5. Hooks

- Register global hooks on the router or per-resource hooks (`before_connect`,
  `after_connect`, `before_message`, `after_message`, etc.).
- Execution order is onion-style: global → parent → child → handler → child →
  parent → global.
- Raise from a `before_*` hook to terminate negotiation early.

## 6. Dependency Injection (How-to)

1) **Choose a factory** – Pass `resource_factory` to `WebSocketRouter`.
2) **Provide services** – Register shared services in the container.
3) **Attach the router** – All route instantiation flows through the configured
   factory.

```python
import falcon.asgi

from falcon_pachinko import ServiceContainer, WebSocketRouter, install

app = falcon.asgi.App()
conn_mgr = install(app)
container = ServiceContainer()
container.register("conn_mgr", conn_mgr)
container.register("db", my_db_pool)

router = WebSocketRouter(resource_factory=container.create_resource)
router.add_route("/rooms/{room}", ChatResource)
router.mount("/ws")
router.attach(app)
```

Configure the Falcon application and its services before calling `attach()`.
`mount()` compiles the router's paths; `attach()` registers them on the real
Falcon app and installs raw-frame media handlers.

### Test-friendly factories

```python
from falcon_pachinko.unittests.resource_factories import resource_factory

router = WebSocketRouter(resource_factory=resource_factory(fake_service))
```

- Inject mocks/spies in tests without bootstrapping the production container.
- See `tests/behaviour/dependency_injection.feature` for an end-to-end example.

## 7. State Management (How-to)

Goal: keep per-connection data mutable yet replaceable.

- **Default:** `self.state` is an in-memory dict shared across nested resources.
- **External store:** Provide `state` via `get_child_context()` to replace the
  proxy with your own mapping or adapter.
- **Pattern:** Use lightweight objects that implement the `MutableMapping`
  protocol so resources remain agnostic to the backing store.

```python
class Parent(WebSocketResource):
    def get_child_context(self):
        return {"state": redis_state_proxy(connection_id=self.scope["id"])}
```

- Hooks are a good place to pre-fill state (e.g., authenticated user,
  transaction IDs).
- Tests can assert state transitions via `WebSocketSimulator` or
  `WebSocketTestClient`.

## 8. Custom Connection Manager Backends (How-to)

`WebSocketConnectionManager` delegates storage to a `ConnectionBackend`
implementation. Use a custom backend for alternative local storage or
instrumentation. The registry owns live `WebSocketLike` objects in one process;
it never serializes, proxies or shares those sockets across processes.

```python
from falcon_pachinko.websocket import ConnectionBackend, WebSocketConnectionManager
from falcon_pachinko import ServiceContainer, WebSocketRouter


class InstrumentedBackend(ConnectionBackend): ...


conn_mgr = WebSocketConnectionManager(backend=InstrumentedBackend(...))
container = ServiceContainer()
container.register("conn_mgr", conn_mgr)
router = WebSocketRouter(resource_factory=container.create_resource)
```

Pass a custom manager through the resource factory. `install(app)` creates a
default manager and returns it; Falcon's slotted ASGI app does not expose it as
`app.ws_connection_manager`.

Backend requirements (see `ConnectionBackend` ABC):

- Raise `ValueError` on duplicate `add_connection`.
- Make `leave_room` and `remove_connection` idempotent.
- Provide read-only `websockets`/`rooms` views and a consistent `snapshot`.
- Ignore or document stale room memberships in `snapshot`.

Tests illustrating this pattern live in:

- `tests/test_connection_manager_unit.py::test_manager_uses_custom_backend`
- `tests/behaviour/custom_connection_backend.feature`

### Clustered deployments

Clustering uses `ClusterFanout` alongside a separate local
`WebSocketConnectionManager`. Each process keeps and sends to its own live
sockets. A `FanoutTransport` carries room leases and serialized `FanoutMessage`
envelopes; it never carries a socket. An envelope is JSON encoded as bytes and
contains `message_id`, `origin_node`, `room`, `payload` and `exclude`. The
transport exchanges string identifiers, floating-point lease durations and byte
envelopes; `listen()` yields bytes and `members()` returns node identifiers.

Give each node a cluster-unique node ID and each connection a cluster-unique
connection ID. Register and group connections through the coordinator, then
publish application payloads through it:

```python
await fanout.add_connection(connection_id, ws)
await fanout.join_room(connection_id, room)
await fanout.publish(room, {"text": "hello"})
await fanout.remove_connection(connection_id)  # on disconnect
```

Start `fanout.run` with `WorkerController` in the application lifespan and stop
the controller during shutdown. The router keeps accepted sockets open,
dispatches incoming frames and calls `on_disconnect` when the session ends.
Each node subscribes while it has local members in a room. It removes the
subscription when the last local member leaves, releases its memberships on
graceful shutdown, and renews leases with a heartbeat (by default, every third
of `lease_ttl`). If a process crashes, its remote membership expires after
`lease_ttl` without a heartbeat.

Fan-out is best effort and not durable: nodes that are down or whose leases
have expired do not receive replayed messages. Per-socket ordering depends on
the transport preserving per-publisher, per-node order; there is no global
ordering guarantee. At-least-once transports can deliver duplicates, and the
coordinator does not deduplicate them. `message_id` is available in the
serialized envelope to applications, but is not added to the WebSocket payload.
A transport publish failure is raised without retry; individual local send
failures do not stop the listener, remove a connection or roll back the publish.
`send_timeout` defaults to 5.0 seconds; any numeric value must be finite and
positive. Pass `None` explicitly for unbounded sends; a blocked send can stall
the sequential listener and delay delivery to other rooms. Existing local
snapshots continue to skip stale local members.

`InMemoryFanoutTransport` is provided for tests. A production Redis or RabbitMQ
adapter must implement only `FanoutTransport` and is outside the scope of this
release. Single-process applications can use `WebSocketConnectionManager` alone
and need no broker.

## 9. Background Workers

- Use `WorkerController` to start/stop async tasks during ASGI lifespan.
- Add middleware with Falcon's `process_startup(scope, event)` and
  `process_shutdown(scope, event)` methods to wire startup and shutdown;
  workers can depend on the same DI container used for WebSocket resources.
- If `start()` fails while creating or scheduling a worker, it closes any
  rejected coroutine, cancels and awaits tasks already scheduled, resets the
  controller and re-raises the original error. The same controller can then be
  started again. Rollback failures are attached to the original error as notes.

```python
import falcon.asgi

from falcon_pachinko import WorkerController, install, worker

app = falcon.asgi.App()
conn_mgr = install(app)

controller = WorkerController()


@worker
async def broadcaster(*, conn_mgr):
    async for ws in conn_mgr.connections():
        await ws.send_media({"type": "ping"})


class WorkerLifecycleMiddleware:
    async def process_startup(self, scope, event):
        del scope, event
        await controller.start(broadcaster, conn_mgr=conn_mgr)

    async def process_shutdown(self, scope, event):
        del scope, event
        await controller.stop()


app.add_middleware(WorkerLifecycleMiddleware())
```

The `@worker` decorator is optional and marks intent only.
`WorkerController.start()` runs only the workers that the application passes to
it. An undecorated async function works in the same way.

`start()` forwards its keyword arguments to each worker, so worker-specific
options are configured at the call site during application startup. Prefer
keyword-only parameters, and validate policy values in a synchronous factory so
`start()` rejects an invalid configuration before it creates the worker's task.
The reference example's `announcement_worker` in section 11 demonstrates this
with its `send_timeout`, `restart_delay`, and `sleep` options.

## 10. Testing Toolkit

- **WebSocketTestClient** – Real websocket client powered by `websockets`,
  designed for integration tests; captures original payloads for assertions,
  while trace representations and `TraceEvent.summary()` show safe metadata. Its
  `connect()` context yields a `WebSocketTestSession`; `WebSocketSession`
  remains a compatibility alias.
- **WebSocketSimulator** – In-memory fake implementing the WebSocket protocol
  for fast unit tests.
- **Live server harness** – `LiveWebSocketServer` serves a real Falcon ASGI app
  on an ephemeral localhost port. The `live_websocket_server` pytest fixture
  provides `start(app)` and a loop-bound `run(awaitable, timeout=...)` helper.
  Connect with `server.connect(path)` to use `WebSocketTestClient` over a real
  RFC WebSocket connection and have the fixture track the client for teardown.
- **Pytest fixtures** – See `tests/behaviour/*.feature` and
  `falcon_pachinko/unittests` helpers for factory utilities.

An async test can use the server directly:

```python
import pytest

from falcon_pachinko.testing import LiveWebSocketServer


@pytest.mark.asyncio
async def test_ping_reply() -> None:
    app = build_app()

    async with LiveWebSocketServer(app) as server:
        async with server.connect("/ws/chat") as session:
            await session.send_json({"type": "ping"})
            assert await session.receive_json() == {"type": "pong"}

        assert server.pop_errors() == ()
```

Entering the server waits for ASGI lifespan startup and listener readiness.
`server.connect()` tracks each client, and server teardown closes any clients
the test leaves open. `server.errors` returns a read-only snapshot of captured
failures; `server.pop_errors()` returns and acknowledges them. The harness
captures exceptions handled by Falcon, exceptions escaping the ASGI callable,
and server-task failures. Unacknowledged failures are grouped in
`LiveServerError` when the test body completed without an exception. If the
test body is already raising, the harness adds captured failures as notes to
that exception so the original failure stays primary.

When `capture_errors=True`, use a fresh Falcon app for each server instance:
the capture handler remains registered on the app after server shutdown.

A startup timeout or ordinary startup exception raises
`LiveServerStartupError`. A shutdown deadline is recorded as
`LiveServerShutdownError` and reported during teardown using the same error
handling. The harness installs its Falcon `Exception` capture handler when the
server starts, replacing a handler registered earlier. If the application needs
a custom handler, register it after startup and have it call
`server.record_error(ex)`; otherwise Falcon may consume the exception before
the harness can report it. For synchronous tests, use the
`live_websocket_server` fixture's `start(app)` and
`run(awaitable, timeout=...)` methods instead. See the
[developer guide's WebSocket lifecycle guidance](developers-guide.md#websocket-lifecycle-acceptance-tests)
for the fixture and custom-handler details.

The `websocket_simulator` pytest fixture (from `falcon_pachinko.testing`) takes
no parameters and yields a `SimulatorRouterHarness`: a pre-mounted router and
app wired to inject a `WebSocketSimulator` into each connection. Register
routes on `harness.router`, then dispatch a connection with
`async with harness.connect(path) as connection: ...`. On teardown the fixture
calls `harness.discard_pending_simulator()`, discarding any simulator staged
for a connection that was never established, so tests do not need to assemble a
router and simulator by hand.

Recommended strategy:

- Unit test pure resource logic with `WebSocketSimulator`.
- Use `pytest-bdd` live-server scenarios as the required acceptance path for
  every WebSocket lifecycle feature. These prove that real Falcon ASGI
  responders keep a socket open and exchange frames over a real connection.
- Keep simulator tests for fast routing, hooks, DI, and connection-manager
  coverage; they complement the live suite and do not replace it.
- The `lifespan_workers.feature` BDD scenarios verify workers running during
  application lifespan; the feature file is not a fixture.

## 11. Reference Example

`examples/reference_app` is a live Falcon ASGI demonstration of nested
workspace, project, and task resources; header authentication; schema-driven
message handling; dependency injection; hooks; a lifespan worker; and
connection-manager cleanup.

Start it from the repository root on `127.0.0.1:8000` using either command:

```bash
python -m examples.reference_app.server
# or
uvicorn --factory examples.reference_app.server:create_app --host 127.0.0.1 --port 8000
```

Connect to `ws://127.0.0.1:8000/ws/workspaces/atlas/projects/triage/tasks` with
headers `x-workspace-token: seekrit` and `x-user: casey`. After Falcon accepts
the connection, `on_session_start` registers the socket in `workspace:atlas`
and sends `session.ready`. Send a JSON text message such as:

```json
{"type":"task.add","task_id":"T-42","title":"Investigate live WebSockets"}
```

The schema dispatcher invokes the task handler, which replies with `task.added`
and publishes a worker-feed event. The lifespan worker broadcasts an
`announcement` with `kind: task_added` to the workspace room. On a normal close
with code `1000`, `before_disconnect` runs before `on_disconnect`, which
removes the connection and records `session.closed`. The app exposes its
container as `app.reference_services` for access to the audit trail,
repository, and connection manager.

Announcement delivery is best effort, and each announcement resolves the room
membership once, then sends to that snapshot. A recipient that has already
disconnected raises `falcon.WebSocketDisconnected`, and each send is bounded by
a timeout, so a recipient that stops accepting frames cannot stall the shared
consumer. A recipient whose send raises a group of those expected failures is
counted once. The worker logs these expected delivery failures at debug level
and keeps consuming, so the remaining recipients still receive the announcement
and later announcements still reach their workspaces.

Other failures are treated as unexpected. The worker logs them with a traceback
and restarts its consuming loop after a fixed delay. An event that was dequeued
when such a failure occurred is dropped rather than replayed. Cancellation
propagates, so lifespan shutdown through `WorkerController.stop()` stops the
worker cleanly. Applications that need stronger delivery guarantees should
adapt this policy to their own requirements.

The worker takes its policy as keyword-only options, passed through
`WorkerController.start()`:

| Option          | Default                      | Meaning                                                          |
| --------------- | ---------------------------- | ---------------------------------------------------------------- |
| `send_timeout`  | `5.0` seconds                | Upper bound on every recipient send.                             |
| `restart_delay` | `1.0` seconds                | Pause before restarting after an unexpected failure.             |
| `sleep`         | `asyncio.sleep`              | Awaitable used for the restart delay; injectable for tests.      |
| `observer`      | `NullAnnouncementObserver()` | Optional telemetry sink; the default discards every observation. |
| `clock`         | `time.monotonic`             | Clock for queue-to-delivery durations; inject the feed's clock.  |

`send_timeout` must be positive and finite; `NaN`, zero, and infinities are
rejected because they would disable the per-send deadline. `restart_delay` must
be finite and non-negative; zero restarts immediately. An invalid value raises
`ValueError` from `WorkerController.start()` before the worker task is created,
so a misconfigured policy fails startup instead of silently disabling delivery
or supervision.

Observation is optional and backend-agnostic. Pass an object implementing
`AnnouncementObserver` to receive one `announcement.consume` span around the
wait for the next feed event, and one `announcement.deliver` span for every
dequeued announcement. The delivery span covers the room snapshot and every
send, so it is also emitted for an empty room and for a snapshot failure.
`announcement.queue_to_delivery` records the duration from the feed's enqueue
timestamp to delivery completion, once per dequeued announcement, including an
empty room or a failed delivery; it excludes idle time before publication.
Delivery failures are counted per affected recipient with the bounded outcome
`disconnected` or `timeout`, so one recipient whose send raises a group of two
disconnects counts once. An `announcement.events.dropped` count is emitted only
when an event had been dequeued and its delivery was abandoned. Restarts are
counted with `announcement.worker.restarts`.

Observations never include workspace identifiers, connection identifiers,
payloads, or exception values; a span always finishes without receiving the
worker's exception or traceback. An observer method that raises `Exception` is
logged at debug level and never affects delivery or supervision. A clock
failure, whether while publishing or after delivery, is also logged at debug
level, yields no duration, and is never counted as a delivery failure or a
dropped event; the announcement is still queued and delivered. `BaseException`
subclasses, including cancellation, propagate and are never swallowed.

The live pytest-bdd feature verifies the full journey, including
`workspace.loaded`, `project.loaded`, `session.open`, `message.received`,
`message.processed`, and `session.closed` for the same connection ID. It also
verifies that an invalid token rejects the handshake and records
`auth.rejected` with reason `invalid_token`. Run it with:

```bash
uv run pytest -q tests/behaviour/test_reference_example_live_steps.py
```

The example router accepts the socket and owns ordered frame reception and
dispatch through its session lifecycle. No application receive loop or direct
`WebSocketResource.dispatch()` call is needed. Use the example as a blueprint.
Adapt its authentication, services, and worker policy to the target application.
