# Migration Guide: Pre-release API → Composable Router

This guide helps existing users move from the early `add_websocket_route`
workflow to the composable `WebSocketRouter` architecture.

## What Changed

- **Mountable router** replaces per-route registration on the Falcon app.
- **Nested resources** allow hierarchical composition with shared per-connection
  state.
- **Schema-first dispatch** via `msgspec` tagged unions and
  `@handles_message("tag")`.
- **Router-level dependency injection** through `resource_factory`.
- **Falcon support range:** The requirement changes from `falcon>=4,<5` to
  `falcon>=4,<4.5`. Falcon 4.5 is unsupported until compatibility is verified
  because the WebSocket adapter uses Falcon's private `_receive()` method. Pin
  Falcon below 4.5 or downgrade an existing installation before resolving
  dependencies.
- **Pluggable connection manager backends** enable alternative local storage;
  see [Clustered deployments](users-guide.md#clustered-deployments) for
  distributed room fan-out.
- **Lifespan-managed workers** supersede `add_websocket_worker`. For the 0.1.0
  release, worker failures surface from `WorkerController.stop()`; the
  reference application's `announcement_worker` is the migration target for
  background delivery, adding an opt-in supervision and delivery policy. See
  [Background Workers](users-guide.md#9-background-workers) and the
  [reference example](users-guide.md#11-reference-example).

## Diagnostic compatibility

Framework-generated diagnostics now omit payload values by default. Strict
unknown-field errors report bounded field names and expected schema metadata;
they no longer include a truncated payload prefix. Setting
`include_payload=True` routes the sample through `DiagnosticSanitizer`; pass a
custom `sanitizer` to supply application-specific sensitive keys or bounds.
Redacted samples are bounded and intended for trusted local debugging.
Conventional-handler DEBUG messages retain their lazy format but now include
only a bounded handler name and exception class.

`HookContext` and `TraceEvent` keep their existing fields, constructors, slots,
equality behaviour and operational payload values, but their representations
now show safe metadata instead of raw or decoded values.
`HandlerInvocationContext` keeps its existing fields and operational payload
values, and its representation also shows safe metadata. It gains two optional
fields. `monotonic_clock: collections.abc.Callable[[], float]` keeps the sixth
positional slot, defaults to `time.monotonic`, and measures dispatch-rejection
time; tests that construct the context directly can inject controlled clock
readings. `target_type` follows it, defaults to `None`, and schema dispatch
sets it to the resolved Struct so a conventional handler without a payload
annotation still receives the typed member. Pass `target_type` by keyword: a
sixth positional argument still binds to `monotonic_clock`. The added fields
change the generated constructor signature, slots and equality inputs, but
existing positional and keyword constructor calls remain valid. Schema dispatch
also emits bounded DEBUG observations on the `falcon_pachinko.dispatcher`
logger; see the [developer guide](developers-guide.md#schema-mode-dispatch).
`TraceEvent.summary()` is new and returns the same kind of metadata. Code that
relied on payload values appearing in `repr()` must read the explicit payload
field at a trusted boundary.

Client session `receive_json()` continues to raise `RuntimeError` with the
`Failed to decode JSON payload` prefix. Its message now reports frame kind and
length, optional expected type, and decoder exception class. The exception has
no vendor cause or context. Simulator and harness JSON decoding continue to
raise `msgspec.ValidationError` for validation failures and
`msgspec.DecodeError` for other decode failures, using fresh errors without
vendor text or chains. Unsupported frame types raise `TypeError` with only the
safe type name. A text frame that cannot be encoded as UTF-8 raises a fresh
`UnicodeError` without frame contents or original exception text; binary-frame
failures and `msgspec` JSON decode failures retain the behaviour described
above.

Close failures still propagate the original close exception. Their trace entry
now records the exception class name instead of its message; caller-supplied
close `code` and `reason` fields retain their values.

## HookManager disconnect-hook compatibility

`HookManager.notify_before_disconnect()` now accepts a prepared `HookContext`
and returns `None`. The router prepares this context itself; only applications
that call the manager directly need to migrate. The former target/socket/code
call remains available for one release and emits `DeprecationWarning`. The
example omits the optional `req` and `params` values; they default to `None`
when a direct caller has no request or route parameters to supply.

```python
from falcon_pachinko import HookContext

# Former call; deprecated and still returns a HookContext during the
# compatibility window.
context = await manager.notify_before_disconnect(resource, ws=ws, close_code=close_code)

# Current call; retain the prepared context because the method returns None.
context = HookContext(
    event="before_disconnect",
    target=resource,
    resource=None,
    ws=ws,
    close_code=close_code,
    error=None,
)
await manager.notify_before_disconnect(context)
```

## Schema tag kinds

A `schema` must now use one kind of tag throughout: either all string tags or
all integer tags. `msgspec` cannot decode a union that mixes them, so a
resource whose class-defined `schema` mixes the two now fails at class
definition with a `TypeError` instead of failing on the first message. This is
the only new rejection; single-kind schemas are unaffected.

`tag=True` asks `msgspec` to use the class name as the tag, so it contributes a
*string* tag and cannot be combined with integer-tagged members. Mixed-tag
schemas raised a defensive error before this release, so they were never
functional: correct the tags rather than expecting the previous behaviour.

A `schema` assigned after class creation still bypasses the class-creation
check. There the configuration `TypeError` propagates during dispatch instead
of reaching `on_unhandled`; it is deliberately not converted into a bad-frame
fallback, which would disguise a broken schema as a malformed message.

## Schema-mode unknown fields

Schema dispatch now rejects undeclared top-level fields before converting a
message to its Struct. Previously the frame was decoded straight into the
schema union, and `msgspec` silently discarded any field the selected Struct
did not declare, so a strict handler ran on a message that violated its
no-extra-fields contract. The dispatcher now decodes the frame generically,
resolves the member from its tag, validates the retained object, and only then
decodes the original frame into the member, passing the handler's strictness.
Wire-level values such as integer mapping keys, `msgspec.Raw` JSON, and exact
`Decimal` numbers therefore still arrive intact, including for a `strict=False`
handler whose message also needs lax coercion.

- A message with an extra top-level field now reaches `on_unhandled` with the
  original frame. Remove the extra field from the sender, or declare it on the
  Struct.
- `@handles_message(..., strict=False)` keeps one meaning in both envelope and
  schema modes: undeclared top-level fields are ignored and lax coercion is
  allowed. A Struct declared with `forbid_unknown_fields=True` still rejects
  extras.
- A field renamed with `rename="camel"` must arrive under its encoded wire
  name (`camelCase`). The Python attribute name is not accepted on the wire.
- Nested Structs keep their own `forbid_unknown_fields` setting; the
  framework's check is shallow.
- A schema member declared with `array_like=True` has no keyed tag on the wire
  and is now rejected with a `TypeError` at class definition.

Envelope handlers use the same key comparison. Their payload is validated
against the annotated Struct's encoded wire names plus its tag field, so a
`rename="camel"` field must arrive as `camelCase` there too, and a tagged
Struct's tag field is no longer reported as an unknown field.

## Reserved lifecycle handlers

The `on_connect`, `on_session_start`, `on_disconnect` and `on_unhandled`
callbacks are reserved: they are driven by the connection lifecycle, and a
peer-chosen envelope `type` can no longer select them — not an alias of one,
not a copy inherited from a parent resource, and not the coroutine behind a
descriptor such as `@classmethod`, `@staticmethod`, `functools.partialmethod`,
`functools.singledispatchmethod`, `functools.cached_property` or `property`. A
tag that normalizes to a reserved name, such as `disconnect`, no longer
resolves; the frame reaches `on_unhandled` with the original frame — its
`str | bytes` message argument, not a decoded payload.

Registering such a callable as a message handler now raises
`ReservedHandlerRegistrationError`, whether through `@handles_message` or
`add_handler`.

Rename a message handler whose name collides with a lifecycle callback, or keep
the tag and register a distinct handler for it explicitly:

```python
class ChatResource(WebSocketResource):
    @handles_message("disconnect")
    async def handle_disconnect(self, ws, payload: object) -> None: ...
```

The reserved tag string itself stays legal for a distinct method; only the
lifecycle callback is refused. See
[Reserved lifecycle names](users-guide.md#reserved-lifecycle-names) in the user
guide for the exact rules.

## Step-by-Step Migration

1) **Install websocket support:**

```python
import falcon.asgi
from falcon_pachinko import websocket

app = falcon.asgi.App()
conn_mgr = websocket.install(app)
```

`websocket.install(app)` initializes the app's connection manager and legacy
WebSocket compatibility helpers. Keep the returned manager in application
state: Falcon's slotted ASGI app does not expose it as
`app.ws_connection_manager`. `router.attach()` registers the composable router
with Falcon. Use a Falcon ASGI application for WebSocket routes.

1) **Replace `add_websocket_route` with a router:**

```python
from falcon_pachinko import WebSocketRouter, WebSocketResource


class ChatResource(WebSocketResource):
    pass


router = WebSocketRouter()
router.add_route("/chat/{room}", ChatResource, history_size=100)
router.mount("/ws")
router.attach(app)
```

- Route paths are **relative to the router mount point**. `mount()` compiles
  the prefix and `attach()` registers the exact and descendant Falcon routes.
  The compatibility form `router.attach(app, "/ws")` also mounts and registers
  the router.
- Resource initializer arguments moved from `args=`/`kwargs=` parameters to
  `*init_args`/`**init_kwargs` positional and keyword capture. Before:
  `router.add_route(path, Resource, args=(1,), kwargs={"n": 2})`; after:
  `router.add_route(path, Resource, 1, n=2)`. The `name` keyword is reserved
  for the route name and is never forwarded to the resource initializer.

1) **Adopt the connection acceptance and session lifecycle:**

- `on_connect(req, ws, **params)` decides whether the router accepts the
  connection. Return a falsey value to reject, `True` to accept with defaults,
  or `AcceptOptions` to select a subprotocol and response headers. The router
  owns acceptance after the `after_connect` hooks. Calling `ws.accept()` in
  `on_connect` remains temporarily supported with a deprecation warning, but
  accepts immediately and changes the hook order for that compatibility path.
- `on_session_start(ws)` runs after acceptance and before router-owned frame
  reception. It also runs before automatic handoff when `receive_loop=False`;
  after it succeeds, the application owns later reception and cleanup.
- The router dispatches frames in order and attempts `on_disconnect()` once for
  each accepted session it owns through cleanup. A successful
  `receive_loop=False` handoff leaves later reception and cleanup to the
  application, so the router does not call `on_disconnect()` for that session.
  Missing peer codes use `1006`. Cancellation preserves an already selected or
  reported code; otherwise it selects `1001` and attempts a best-effort close
  on the accepted transport. It propagates `CancelledError` after cleanup.
  Unexpected receive or handler failures close with `1011` and propagate after
  cleanup.

`router.attach()` also enables raw TEXT and BINARY input for all WebSocket
routes on the app, preserving its outgoing serializers. For manually mounted
routers, call `configure_raw_frame_media(app)` before Falcon constructs any
WebSocket. Either entry point warns when replacing customized inbound handlers;
Falcon's default decoding remains in effect if neither is used.

1) **Adopt resource composition and state sharing:**

- Move nested paths into `add_subroute` calls inside the parent resource.
- Use `self.state` (provided automatically) to share connection-scoped data.
- Override `get_child_context()` to inject custom state stores when needed.

1) **Switch to schema-driven dispatch:**

- Define a `msgspec` union `schema` on the resource.
- Register handlers with `@handles_message("tag")` or `on_tag` methods.
- Replace legacy `on_message` fallbacks with `on_unhandled`.

The normal Falcon router path runs `on_websocket()`, which negotiates and then
runs the accepted `WebSocketSession`. Its sequential receive loop awaits each
resource dispatch before reading another frame. Returning normally from
`on_unhandled` keeps the session open. For manual negotiation, call
`await router.negotiate(req, ws)`: it returns `None` for a rejected connection
or an accepted session that has not run `on_session_start()`. Manual dispatch
must finish the session with `await session.aclose()`. If `run()` is active in
another task, `aclose()` waits without a timeout; cancel and await that task to
bound shutdown.

1) **Wire dependency injection via `resource_factory`:**

```python
from falcon_pachinko import ServiceContainer, WebSocketRouter, install

container = ServiceContainer()
conn_mgr = install(app)
container.register("conn_mgr", conn_mgr)
router = WebSocketRouter(resource_factory=container.create_resource)
```

- Tests can supply alternate factories (see
  `falcon_pachinko.unittests.resource_factories.resource_factory`).

Envelope handlers whose payload annotations reject `None` no longer receive
`None` for omitted or JSON `null` payloads; these messages now reach
`on_unhandled`. Annotate the payload as `T | None` to accept them. Until
[#283](https://github.com/leynos/falcon-pachinko/issues/283) is fixed, however,
a non-null JSON object with a `msgspec.Struct | None` annotation can raise
`TypeError` under strict validation. As a workaround, use
`@handles_message("type", strict=False)` or register the handler on its
concrete resource class with
`MyResource.add_handler("type", handler, payload_type=Payload | None,
strict=False)`,
where `MyResource` is the `WebSocketResource` subclass used by the router.
This relaxes strict `msgspec.Struct` field validation and enables non-strict
conversions, so use it only when that trade-off is acceptable.

1) **Update connection manager usage:**

- Instantiate `WebSocketConnectionManager` with a backend when needed:

```python
from falcon_pachinko import ServiceContainer, WebSocketRouter
from falcon_pachinko.websocket import WebSocketConnectionManager, MyBackend

conn_mgr = WebSocketConnectionManager(backend=MyBackend(...))
container = ServiceContainer()
container.register("conn_mgr", conn_mgr)
router = WebSocketRouter(resource_factory=container.create_resource)
```

Use a custom manager through resource injection. `install(app)` creates and
returns the default manager; Falcon's slotted ASGI app does not expose it as
`app.ws_connection_manager`.

- `broadcast_to_room`, `connections`, and `send_to_connection` are now `async`
  and propagate errors directly.

1) **Move background tasks to lifespan workers:**

- Replace `add_websocket_worker` with `WorkerController` and Falcon middleware
  `process_startup(scope, event)` / `process_shutdown(scope, event)` methods to
  start and stop workers.
- Carry over any supervision the old worker performed itself. For the 0.1.0
  release, a worker that fails while running ends its task and is reported by
  `stop()`; a worker that must survive failures needs its own retry loop. The
  reference example's `announcement_worker` is one worked policy: it bounds
  each send, absorbs recipient disconnects and timeouts, restarts after
  unexpected failures while dropping the in-flight event, and accepts an
  optional telemetry observer. Its keyword options are documented in the
  [reference example](users-guide.md#11-reference-example).

1) **Move WebSocket work into the supported lifecycle:**

- Keep request-metadata checks and rejection in `on_connect`. Return `False`
  to reject, `True` for default acceptance, or `AcceptOptions` to choose a
  subprotocol and response headers. The router performs the one real accept.
- Remove calls to `ws.accept()`. They remain temporarily supported with a
  `DeprecationWarning`, but router acceptance is the supported path and a
  second accept raises `LifecycleError`.
- The compatibility call performs acceptance immediately inside `on_connect`,
  so `after_connect` hooks run after acceptance for that resource. A false
  decision after this call closes and finalizes the accepted session. Moving to
  a boolean or `AcceptOptions` return removes this ordering exception and
  restores `after_connect` before acceptance.
- Move sends and receives out of `on_connect` and into `on_session_start`,
  which runs after the handshake. This is the supported place for a hello frame
  or a deadline-bound authentication exchange. Before acceptance,
  `send_media()`, `receive_media()` and `receive_text()` raise `LifecycleError`
  with a pointer to `on_session_start`.
- For manual dispatch, call `await router.negotiate(req, ws)`. It returns
  `None` for a rejected connection or an accepted `WebSocketSession` that has
  not started; dispatch through `session.resource` and close it with
  `await session.aclose()` when finished. If session execution is active in
  another task, `aclose()` waits for it without a timeout; cancel and await the
  run task to bound shutdown. `on_websocket()` performs both negotiation and
  session execution for normal Falcon routing.
- Router negotiation's `WebSocketSession` is the server-side handle.
  `WebSocketTestClient.connect()` yields a `WebSocketTestSession` client
  facade. Direct imports of the older
  `falcon_pachinko.testing.client.WebSocketSession` name remain as a
  compatibility alias; prefer the distinct `WebSocketTestSession` name.
- Update code that depends on raw socket identity or
  `isinstance(ws, falcon.asgi.WebSocket)`. The supplied socket is a guarded
  forwarding wrapper with read-only `phase` and `close_code`; other public
  attributes are forwarded, but wrapper identity differs from Falcon's
  transport.
- On the supported boolean/`AcceptOptions` path, `after_connect` runs
  child → parent → global before acceptance. Its `HookContext.result` is a
  boolean view of the decision; changing it does not change the already-made
  `on_connect` decision. A rejected unaccepted socket receives no disconnect
  hooks. For accepted sessions, `before_disconnect` runs global to parent to
  child, followed exactly once by the innermost `on_disconnect`.
- Manual `HookManager` callers must pass one `HookContext` to
  `notify_before_disconnect()`, rather than separate `target`, `ws` and
  `close_code` arguments. Preserve the final error when constructing it:

  ```python
  from falcon_pachinko import HookContext, HookEvent

  await hook_manager.notify_before_disconnect(
      HookContext(
          event=HookEvent.BEFORE_DISCONNECT,
          target=resource,
          resource=None,
          ws=ws,
          close_code=close_code,
          error=error,
      )
  )
  ```

- Custom transports returned by `simulator_factory`, and other
  `WebSocketLike` implementations, must provide `send_text(message)` and
  `receive_text()`. Their `send_media` implementation must accept its media
  argument positionally (`send_media(media, /)`) to match the updated protocol.

### Route Template Compatibility

Before an upgrade, applications should audit configured templates whose literal
path text contains regular-expression metacharacters such as `.`, `+`, `?`,
`*`, brackets, parentheses, `^`, `$`, or `|`. Route matching now treats text
outside placeholders as literal, so a route containing `child.v1` matches that
exact text rather than regex alternatives such as `child/v1`. Applications that
relied on regex expansion should update their configuration; arbitrary
regex-shaped templates were not a supported route syntax.

Placeholders use the form `{name}`, where `name` is a unique Python identifier.
Each captures one or more non-slash characters. A path segment can contain one
placeholder or a terminal adjacent pair such as `{left}{right}`; other
multi-placeholder layouts in one segment are rejected as ambiguous. Braces are
reserved for placeholders, so unmatched or nested braces are invalid. Invalid
names, repeated names, ambiguous layouts, and a placeholder name repeated
between a mount prefix and its route raise `ValueError` during route
registration or mounting, before the route can handle a connection.

## Testing Checklist

- **Unit tests:** cover resource constructors, state handling, and any custom
  connection backend logic.
- **Live acceptance tests:** for each WebSocket lifecycle feature, add a
  `pytest-bdd` scenario using `live_websocket_server` and `WebSocketTestClient`
  against a Falcon ASGI app configured with `router.attach()`. This verifies
  the real responder and socket lifecycle.
- **Simulator tests:** keep `WebSocketSimulator` coverage for fast unit and
  behavioural checks of routing, hooks, dependency injection, and resource
  logic. Simulator tests complement the live acceptance path; they do not
  replace it.
- `WebSocketSimulator.pending_outbound()` was removed. Use
  `len(simulator.sent_messages)` for an immediate count, or
  `await connection.wait_for_sent_count(count)` to wait for the connection to
  record that many outbound frames.

## Common Pitfalls

- Calling `router.mount(prefix)` without registering the router on the Falcon
  app leaves requests unrouted. Follow it with `router.attach(app)` to register
  the exact and descendant paths.
- When registering Falcon routes manually, use a terminal `{name:path}` route
  for descendants. The converter name may be any valid field name; prefer
  `router.attach(app, prefix)` when manual registration is not required.
- Custom backends must implement *all* methods from `ConnectionBackend`,
  raising `ValueError` on duplicate IDs and ignoring stale room entries in
  `snapshot` or documenting alternative semantics.
- When migrating message handlers, ensure schema tags match incoming payloads;
  extra fields are rejected unless `strict=False` is used on
  `@handles_message`. This now applies to schema mode too, where extras were
  previously discarded before validation.
- Keep every member of a `schema` on the same tag kind. Mixing string and
  integer tags now raises `TypeError` at class definition rather than failing
  on the first frame; see *Schema tag kinds* above.
- Import `ValidationError` from `falcon_pachinko.utils` when handling payload
  validation failures. It is the same class as `msgspec.ValidationError`, so
  existing handlers remain compatible. Decode failures still reach
  `on_unhandled`, while errors raised inside a handler propagate.

## Done?

- Remove deprecated calls to
  `app.add_websocket_route`/`create_websocket_resource`.
- Update documentation links to point at `docs/users-guide.md`.
- Re-run `make check-fmt`, `make typecheck`, `make lint`, and `make test` to
  confirm the upgraded codebase passes all gates.
