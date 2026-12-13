# Falcon-Pachinko: Asynchronous WebSocket Routing in Falcon

## 1. Introduction

The Falcon Web Framework is recognized for its performance, reliability, and
minimalist design, making it a popular choice for building RESTful APIs and web
application backends in Python.[^1] While Falcon provides foundational support
for WebSocket connections through its ASGI (Asynchronous Server Gateway
Interface) integration[^2], it currently lacks a higher-level abstraction for
routing and handling WebSocket messages in a manner analogous to its
well-regarded HTTP routing and request handling mechanisms. This limitation
often requires developers to implement custom dispatch logic within a single
WebSocket handler, which can become complex for applications with rich
real-time interaction.

This report presents a design proposal for an extension library, tentatively
named "Falcon-Pachinko," aimed at addressing this gap. The proposed library
will provide a structured and Falcon-idiomatic approach to routing WebSocket
messages based on their content (e.g., a 'type' field in a JSON payload) and
managing WebSocket connections. Furthermore, it will include a mechanism for
associating background workers (such as pollers or publish/subscribe event
handlers) with active WebSocket connections to facilitate server-initiated
updates to clients.

The design prioritizes leveraging Falcon's existing capabilities and adhering
to its core principles, particularly the principle of least surprise for
developers already familiar with Falcon's HTTP paradigm. The AsyncAPI document,
as specified in the use case, will be treated as a design artefact informing
the structure of messages and interactions, rather than being directly consumed
by the library at runtime. This document will first survey existing solutions
and identify the specific needs addressed by the proposed extension. It will
then detail the core components and API of Falcon-Pachinko, followed by an
illustrative use case. Finally, potential future enhancements and conclusions
will be discussed.

## Current implementation: Falcon routing and session contract

The implementation uses `falcon.asgi.App`. Applications call
`router.mount(prefix)` to compile the mount and nested paths, then
`router.attach(app)` to register the exact mount and greedy descendant route.
The compatibility form `router.attach(app, prefix)` also mounts and attaches in
one call. Attachment enables pass-through TEXT and BINARY input in the app's
shared WebSocket media-handler mapping, preserving configured outgoing
serializers. The public `configure_raw_frame_media(app)` helper provides the
same setup for manually mounted routers and other Falcon WebSocket routes.

After Falcon routes a connection to the router, `on_connect()` returns a falsey
value to reject, `True` to accept with defaults, or `AcceptOptions` to select a
subprotocol and response headers. The router accepts after `after_connect`
hooks. The deprecated `ws.accept()` compatibility path accepts immediately
inside `on_connect()` and changes that hook order. After acceptance,
`WebSocketSession.run()` invokes `on_session_start()` before receiving frames,
then invokes `WebSocketResource.dispatch()` in order until the session ends.
The driver handles Falcon's `WebSocketDisconnected` exception and the
simulator's framework-independent package signal. It attempts `on_disconnect`
once for each accepted session when the router owns cleanup. A missing peer
code uses `1006`; unexpected receive or dispatch failures close with `1011` and
propagate. Cancellation preserves an already selected or reported code;
otherwise it selects `1001` and attempts a best-effort close on the accepted
transport. Shielded cleanup continues through each disconnect stage once, even
when the caller is cancelled again. Rejected connections and failed
`on_connect` calls do not call the callback. The optional host telemetry
contract observes these lifecycle operations without changing error or
cancellation behaviour; see
[Optional lifecycle metrics and tracing](#optional-lifecycle-metrics-and-tracing).

The diagrams below show the router-owned session path.

### WebSocket session lifecycle

```mermaid
stateDiagram-v2
    accTitle: WebSocket session state transitions
    accDescr {
        The session starts while the router runs on_connect. A falsey result
        rejects the upgrade; an accepting result leads to router acceptance,
        on_session_start and the receive and dispatch loop. Disconnect,
        failure or cancellation leads to cleanup and the disconnected state.
    }

    [*] --> Connecting
    Connecting --> Accepted: on_connect returns True or AcceptOptions
    Connecting --> Closed: on_connect returns falsey
    Accepted --> Receiving: accept() then on_session_start
    Receiving --> Receiving: receive_media() and dispatch(ws, raw)
    Receiving --> CleanDisconnect: WebSocketDisconnected
    Receiving --> Failed: dispatch exception
    Receiving --> Cancelled: task cancellation
    CleanDisconnect --> Disconnected: on_disconnect(peer code or 1006)
    Failed --> Disconnected: close(1011), on_disconnect(ws, 1011)
    Cancelled --> Disconnected: best-effort close(1001), on_disconnect(ws, 1001)
    Closed --> [*]
    Disconnected --> [*]
```

**Figure: Router-owned WebSocket session states from connection through
acceptance, frame dispatch and disconnect cleanup.**

```mermaid
sequenceDiagram
    accTitle: Falcon WebSocket responder lifecycle
    accDescr {
        Falcon routes the connection to WebSocketRouter, which calls on_connect
        and after_connect before acceptance. The router then calls
        on_session_start, receives and dispatches frames until disconnect, and
        calls on_disconnect with the final close code.
    }

    participant Client
    participant FalconApp
    participant WebSocketRouter
    participant WebSocketResource
    participant WebSocket

    Client->>FalconApp: WebSocket connection
    FalconApp->>WebSocketRouter: on_websocket(req, ws)
    WebSocketRouter->>WebSocketResource: on_connect(req, ws, params)
    WebSocketResource-->>WebSocketRouter: continue session
    WebSocketRouter->>Hooks: after_connect
    WebSocketRouter->>WebSocket: accept()
    WebSocketRouter->>WebSocketResource: on_session_start(ws)
    loop Until disconnect
        WebSocketRouter->>WebSocket: receive_media()
        WebSocket-->>WebSocketRouter: raw str or bytes frame
        WebSocketRouter->>WebSocketResource: dispatch(ws, raw)
    end
    WebSocketRouter->>WebSocketResource: on_disconnect(ws, close_code)
```

**Figure: Falcon routes a WebSocket connection to the router, which negotiates,
accepts, starts the session, dispatches frames, and calls the disconnect hook.**

This implemented contract supersedes the future-tense responder and receive
loop descriptions in the original proposal below.

### Optional lifecycle metrics and tracing

An application may assign a synchronous host adapter to
`WebSocketRouter.lifecycle_observer` before serving requests. The default is
`None`, and assigning `None` disables instrumentation. Router constructor
signatures do not change, and the package does not install a telemetry SDK,
exporter, or global configuration. Each connection retains the observer
selected when negotiation starts, including through acceptance and cleanup.

The contracts in `falcon_pachinko.observability` are `LifecycleObserver`,
`LifecycleObservationEvent`, `LifecycleSpan`, and `LifecycleSpanResult`. The
observer's `record_operation(event)` method receives an immutable event with a
monotonic duration and bounded categorical fields. `start_span(name)` returns a
host-owned span or `None`; the framework finishes a returned span once with an
immutable result. The host adapter owns SDK setup, sampling, aggregation, and
export.

For each completed operation, the host adapter increments the counter
`falcon_pachinko.websocket.lifecycle.operations` and records its duration in
seconds in the histogram
`falcon_pachinko.websocket.lifecycle.operation.duration`. The span names are
`falcon_pachinko.websocket.negotiation`, `falcon_pachinko.websocket.session`,
and `falcon_pachinko.websocket.finalization`.

| Field                 | Fixed values                                                                                   |
| --------------------- | ---------------------------------------------------------------------------------------------- |
| `operation`           | `negotiation`, `acceptance`, `session_start`, `receive_termination`, `finalization`, `cleanup` |
| `outcome`             | `succeeded`, `rejected`, `failed`, `cancelled`                                                 |
| `failure_category`    | `none`, `application`, `transport`, `cleanup`, `cancelled`, `other`                            |
| `close_code_category` | `unknown`, `normal`, `going_away`, `protocol_error`, `server_error`, `abnormal`, `other`       |

These fields produce at most 1,008 label combinations per metric instrument.
Events and spans include no connection, room, node, or message identifiers; raw
paths or URLs; payloads; credentials; exception messages; or arbitrary
exception class names. Successful frames do not each emit an event: the receive
measurement describes termination of the whole receive loop. Cleanup records
errors returned as values as well as raised errors. Observer callbacks must
return promptly; exceptions, including adapter-raised cancellation, are
suppressed so instrumentation cannot change WebSocket error precedence,
cancellation, or cleanup. See the
[developer guide](developers-guide.md#optional-lifecycle-metrics-and-tracing)
for the adapter and category details.

## 2. Literature Survey and Existing Solutions

Before detailing the proposed design, it is pertinent to survey existing
WebSocket handling mechanisms within Falcon and other relevant Python web
frameworks and libraries. This provides context and helps identify established
patterns and potential areas for improvement.

### 2.1. Falcon's Native WebSocket Capabilities

Falcon's support for WebSockets is built upon the ASGI WebSocket Specification
and is available in its ASGI applications.[^2] Developers can add WebSocket
support to a route by implementing an
`async def on_websocket(self, req, websocket)` responder method within a
resource class.[^1] This method is invoked when a WebSocket handshake request
is successfully routed.

The `falcon.asgi.WebSocket` object provided to this responder offers methods
for managing the connection lifecycle, such as `accept()`, `close()`,
`receive_text()`, `receive_data()`, `send_text()`, and `send_data()`.[^2]
Falcon also handles events like lost connections by raising a
`WebSocketDisconnected` exception. Middleware components and media handlers can
be used to augment WebSocket flows, similar to regular HTTP requests.[^2]

However, Falcon's native support routes an entire WebSocket connection to a
single `on_websocket` handler. For applications requiring dispatch based on
incoming message types (e.g., in a chat application with different commands
like 'send_message', 'user_typing', etc.), developers must implement this logic
manually within the `on_websocket` method. This can lead to large, complex
conditional structures that are difficult to maintain and test.

### 2.2. Starlette

Starlette, a lightweight ASGI framework, provides robust WebSocket support. It
uses `WebSocketRoute` for defining WebSocket endpoints, which can be an `async`
function or an ASGI class like `WebSocketEndpoint`.[^3] The `WebSocketEndpoint`
class typically offers methods like `on_connect`, `on_receive`, and
`on_disconnect` to handle different phases of the WebSocket lifecycle, although
the specifics of `WebSocketEndpoint` are not fully detailed in the reviewed
material.[^3] The `starlette.websockets.WebSocket` class itself provides
comprehensive methods for interaction, including `accept()`, `close()`, various
`send_*` and `receive_*` methods (for text, bytes, JSON), and iterators for
messages.[^4] Starlette's routing is path-based; message content-based dispatch
within an endpoint remains a manual task for the developer.

### 2.3. Django Channels

Django Channels extends Django to handle WebSockets and other protocols beyond
HTTP, built on ASGI.[^5] It introduces concepts like `Consumers` (analogous to
Django views but for WebSockets and other protocols) which handle the lifecycle
of a connection (e.g., `connect`, `disconnect`, `receive`).[^6] Routing is
managed by `ProtocolTypeRouter` (to distinguish between HTTP, WebSocket, etc.)
and `URLRouter` (for path-based routing to consumers).[^5] A key feature of
Channels is the "channel layer," an abstraction for inter-process communication
(often backed by Redis), allowing different parts of an application, including
background tasks, to send messages to WebSockets.[^5] While powerful, Django
Channels is a comprehensive system deeply integrated with Django, representing
a more heavyweight solution than what is typically sought for a Falcon
extension.

### 2.4. FastAPI

FastAPI, built on Starlette, leverages Starlette's WebSocket capabilities.[^7]
It provides a decorator, `@app.websocket("/ws")`, to define WebSocket
endpoints.[^7] Similar to Falcon and Starlette's basic function endpoints, this
decorator typically maps a path to a single asynchronous function that manages
the entire WebSocket connection lifecycle, including accepting the connection,
receiving messages in a loop, and sending responses.[^7] Message dispatch based
on content within this function is a manual implementation detail.

### 2.5. `websockets` Library

The `websockets` library is a focused Python library for building WebSocket
servers and clients, emphasizing correctness, simplicity, and performance.[^8]
It is built on `asyncio` and provides a coroutine-based API. While excellent
for implementing the WebSocket protocol itself (e.g., `serve` for servers,
`connect` for clients), it is not a web framework extension and does not offer
higher-level routing or integration with framework components like Falcon's
resources or request objects.[^8] Its primary goal is protocol implementation
rather than framework-level application structure.

### 2.6. Gap Analysis and Opportunity

The survey reveals that while Falcon has basic ASGI WebSocket support, it lacks
a dedicated mechanism for structured message routing and handling within a
WebSocket connection that is analogous to its HTTP request handling. Frameworks
like Django Channels offer very comprehensive solutions but come with
significant architectural overhead. Starlette and FastAPI provide clean
WebSocket endpoint definitions but still require manual message dispatch logic
within those endpoints.

This identifies a clear opportunity for a Falcon extension that:

1. Provides a routing mechanism for incoming WebSocket messages based on their
   content (e.g., a 'type' field).

2. Offers a class-based structure for WebSocket handlers, similar to Falcon's
   HTTP resources, promoting organization and reusability.

3. Integrates a system for managing active connections to allow background
   workers to easily send messages to specific clients or groups of clients.

4. Achieves this in a lightweight, Falcon-idiomatic manner, consistent with the
   framework's philosophy of minimalism and developer experience.

The proposed Falcon-Pachinko library aims to fill this gap.

## 3. Proposed Design for Falcon WebSocket Extension ("Falcon-Pachinko")

The design of the Falcon-Pachinko extension is guided by the core principles of
leveraging Falcon's existing strengths, maintaining consistency with its HTTP
API, adhering to the principle of least surprise for Falcon developers, and
ensuring the extension remains lightweight.

### 3.1. Core Principles

- **Leverage Falcon's ASGI Foundation**: The extension will build upon Falcon's
  existing `falcon.asgi.App` and `falcon.asgi.WebSocket` components[^1],
  ensuring seamless integration with the ASGI ecosystem.

- **Consistency with Falcon HTTP API**: The patterns for defining routes and
  resource handlers for WebSockets will closely mirror those used for HTTP,
  making the extension intuitive for existing Falcon users.

- **Principle of Least Surprise**: Developers familiar with Falcon should find
  the concepts and API of Falcon-Pachinko familiar and predictable.

- **Lightweight and Minimal Dependencies**: The core extension should introduce
  minimal overhead and dependencies, focusing on in-process functionality for
  common use cases.

### 3.2. Key Components

The extension will revolve around three primary components:

1. `WebSocketResource`: A base class that developers will inherit from to create
   WebSocket handlers. This class will provide lifecycle methods and a
   mechanism for dispatching incoming messages to specific handler methods.

2. **Message Dispatcher**: Integrated within the `WebSocketResource`, this
   mechanism will route incoming messages (assumed to be structured, e.g., JSON
   with a 'type' field) to appropriate asynchronous methods within the resource.

3. `WebSocketConnectionManager`: A central object responsible for tracking
   active WebSocket connections and managing logical groups or "rooms" of
   connections. This manager will be the primary interface for background
   workers to send messages to clients.

### 3.3. Application Integration

To enable the extension and its shared components, a simple setup step will be
required, typically during application initialization:

```python
import falcon.asgi
import falcon_pachinko

app = falcon.asgi.App()
conn_mgr = falcon_pachinko.install(app)
```

`install()` creates and returns the `WebSocketConnectionManager`. Falcon's
slotted ASGI app does not expose it as `app.ws_connection_manager`, so retain
the return value and inject it into resources or workers. Apps that support
instance attributes also receive the legacy compatibility helpers.

### 3.4. Routing WebSocket Connections

Analogous to Falcon's HTTP routing (`app.add_route()`), the extension
originally provided `app.add_websocket_route()` to associate a URL path with a
`WebSocketResource`.

> **Deprecated**: Use :meth:`falcon_pachinko.router.WebSocketRouter.add_route`
> instead.

```python
from falcon_pachinko import WebSocketRouter

router = WebSocketRouter()
router.add_route("/chat/{room_name}", ChatRoomResource, history_size=100)
router.mount("/ws")
router.attach(app)
```

When a WebSocket upgrade request matches this path, Falcon-Pachinko will
instantiate `ChatRoomResource` with the provided arguments and manage the
connection lifecycle. Path parameters like `{room_name}` are supplied to the
resource's `on_*` methods, while options such as `history_size` are applied
during construction.

```mermaid
sequenceDiagram
    actor Developer
    participant App
    participant WebSocketConnectionManager as Manager
    participant RouteSpec

    Developer->>App: add_websocket_route(path, resource_cls, *args, **kwargs)
    App->>Manager: _add_websocket_route(path, resource_cls, *args, **kwargs)
    Manager->>RouteSpec: create RouteSpec(resource_cls, args, kwargs)
    Manager->>Manager: Store RouteSpec in _websocket_routes[path]

```

#### 3.4.1. Programmatic Resource Instantiation

Application code can also create a resource instance directly using
`app.create_websocket_resource(path)`. This helper returns a new object of the
class registered for `path` or raises `ValueError` if no such route exists.

> **Deprecated**: A :class:`WebSocketRouter` and its `add_route` API should be
> used to instantiate resources.

```python
chat_resource = app.create_websocket_resource("/ws/chat/{room_name}")
```

Each call yields a fresh instance so that connection-specific state can be
maintained independently.

```mermaid
sequenceDiagram
    participant App
    participant WebSocketConnectionManager as Manager
    participant RouteSpec
    participant WebSocketResource as Resource

    App->>Manager: create_websocket_resource(path)
    Manager->>Manager: Lookup RouteSpec in _websocket_routes[path]
    Manager->>RouteSpec: Access resource_cls, args, kwargs
    Manager->>Resource: Instantiate resource_cls(*args, **kwargs)
    Manager-->>App: Return Resource instance

```

### 3.5. The `WebSocketResource` Class

The `WebSocketResource` class is central to handling WebSocket interactions.
Developers will subclass it to implement their application-specific WebSocket
logic.

- **Lifecycle Methods**:

  - `async def on_connect(self, req, ws, **params) -> bool | AcceptOptions`:
    Decide whether the router accepts the WebSocket connection. Return a falsey
    value to reject, `True` to accept with defaults, or `AcceptOptions` to
    select a subprotocol or response headers. `req` is the standard Falcon
    `Request` associated with the HTTP upgrade, and `ws` is the guarded
    `WebSocketLike` connection. The router accepts after `after_connect` hooks.
    Calling `ws.accept()` remains temporarily supported with a deprecation
    warning, but accepts immediately and changes the hook order. Move messages
    and active-session work to `on_session_start()`.

  - `async def on_session_start(self, ws: WebSocketLike) -> None`: Runs after
    acceptance and before frame reception. Use it to send a ready frame,
    register the accepted socket, or perform active-session setup. Its failures
    close the connection and still run disconnect cleanup.

  - `async def on_disconnect(self, ws: WebSocketLike, close_code: int)`: The
    router attempts this once whenever it owns cleanup for an accepted session,
    including failure in `on_session_start()` or message dispatch. `close_code`
    is the peer's code or 1006 when missing. Cancellation preserves an already
    selected or reported code; otherwise it selects 1001 and attempts a
    best-effort close on the accepted transport. Shielded cleanup continues
    through each disconnect stage once, even when the caller is cancelled again.
    Unexpected receive or handler failures close with 1011 and propagate.
    Rejected negotiations and failed `on_connect()` calls do not call it.

  - `async def on_unhandled(self, ws: WebSocketLike, message: Union[str,
    bytes])`
    :
    A fallback handler for messages that are not dispatched by the more
    specific message handlers. This can be used for raw text/binary data or
    messages that don't conform to the expected structured format.

- State Management:

  By default, an instance of a WebSocketResource is created per connection,
  allowing self to hold connection-specific state. However, for applications
  with very high connection counts (e.g., 10k+ sockets), attaching significant
  state to each instance can lead to high memory consumption. To mitigate this,
  the resource's self.state attribute will be a swappable, dictionary-like
  proxy. Developers can replace it with a proxy to an external session store
  (e.g., a Redis hash or an in-memory LRU cache) to manage state efficiently at
  scale. The property lazily creates a plain ``dict`` but can be reassigned to
  a thread-safe mapping backed by Redis or another store when operating at high
  concurrency.

### 3.6. Message Handling and Dispatch

A key feature of Falcon-Pachinko is its ability to dispatch incoming WebSocket
messages to specific handler methods within the `WebSocketResource`. The
resource handles decoding and handler resolution; the router-owned session
driver controls frame reception and dispatch order.

- **Message Format Assumption**: The dispatch mechanism assumes messages are
  JSON objects containing a 'type' field that acts as a discriminator, for
  example: `{"type": "userTyping", "payload": {"isTyping": true}}`.

- **Dispatch Mechanisms**: Two equivalent mechanisms are provided for
  registering message handlers. The `@handles_message` decorator is the
  canonical, recommended approach as it is explicit and robust. The naming
  convention is offered as a best-effort convenience.

  1. **By Decorator (Canonical)**: For explicit and robust registration, the
     `@handles_message` decorator should be used. This is the preferred method
     as it is not subject to potential ambiguities with non-standard tag names.

  2. **By Convention (Convenience)**: As a convenience, a handler can be
     defined by creating a method named `on_{type_discriminator}`. The
     framework applies a best-effort conversion that:

     - Lowercases the discriminator and converts ASCII camelCase/PascalCase to
       `snake_case`.
     - Replaces any non-alphanumeric characters (including non-ASCII glyphs and
       dotted segments) with underscores.

     When both a decorator registration and a convention match exist, the
     decorator wins. Convention-based handlers always use strict payload
     validation; opting into `strict=False` requires the decorator form.
     Consequently, the naming convention remains best-effort and is primarily
     suited to simple ASCII tags.

     The set of conventional names a class will resolve is computed once, in
     `__init_subclass__`, and stored as `_conventional_handler_names`. Dispatch
     consults that allowlist before it touches an attribute, rather than
     deriving a name from the peer's `type` and calling `getattr`. Fixing the
     set at class creation keeps the decision with the class author, who is the
     only party that can judge which `on_*` methods are message handlers.

     The allowlist admits only a plain coroutine function. Class creation
     inspects each `on_*` attribute with `inspect.getattr_static` rather than
     `getattr`, so a descriptor named `on_*` cannot run, or raise, while the
     class is being created. That also means `@staticmethod` and `@classmethod`
     coroutines are not admitted: the dispatcher passes the resource instance
     in the `self` position, which a static method does not accept and a class
     method would receive as the class. `functools.partialmethod` is excluded
     for two reasons: from Python 3.13 the coroutine test unwraps it, so the
     raw descriptor would be admitted on some interpreters and not others, and
     class lookup yields a generated wrapper rather than the function the test
     saw. Only the conventional path narrows this way; explicit registration
     with `@handles_message` or `add_handler` is unaffected.

     The callbacks `on_connect()`, `on_session_start()`, `on_disconnect()` and
     `on_unhandled()` are reserved and never admitted to the allowlist, along
     with any alias or inherited copy of them. They are lifecycle-driven, so a
     peer-chosen tag that names one would let a remote client drive cleanup for
     a live socket.
     The wrappers that hide the underlying function are unwrapped before
     identity is compared: a `functools.partial`, a `@handles_message`
     descriptor, a standard-library descriptor family
     (`functools.partialmethod`, `functools.singledispatchmethod`,
     `functools.cached_property`, `property`), a `classmethod` or
     `staticmethod` object, a bound method, and the generated class-view of
     the `functools` descriptors. A `functools.wraps` wrapper is deliberately
     *not* unwrapped: it is a distinct function that only borrows metadata, so
     unwrapping `__wrapped__` would over-reject an unrelated handler.
     An alias under a neutral name therefore cannot drift into the
     peer-reachable registry. A reserved tag is instead treated as unhandled:
     the explicit registry is consulted first by exact tag string, and only
     when it holds no handler for that string does the frame reach
     `on_unhandled(self, ws, raw)`. Registration is refused on the same terms:
     `WebSocketResource.add_handler` and `@handles_message` raise
     `ReservedHandlerRegistrationError` for a callable implementing a reserved
     callback, while the reserved tag string stays legal on a distinct method.
     The decorator classifies the callback before it validates the handler
     signature, so a decorated lifecycle method is refused for being reserved
     rather than for the shape its lifecycle signature has; aliases and
     inherited copies, which cannot be judged until the class exists, are
     refused at class creation.

  ```python
  from falcon_pachinko import WebSocketLike, WebSocketResource, handles_message
  import msgspec as ms


  class NewChatMessage(ms.Struct):
      text: str


  class ChatMessageHandler(WebSocketResource):
      # Dispatched explicitly by decorator (canonical approach)
      @handles_message("new-chat-message")
      async def on_new_chat_message(
          self, ws: WebSocketLike, payload: NewChatMessage
      ) -> None:
          print(f"NEW MESSAGE: {payload.text}")
  ```

- **Automatic Deserialization and Strictness**: For routed messages where the
  handler's `payload` parameter is type-annotated with a `msgspec.Struct`, the
  library validates and deserializes the payload with `msgspec`. Envelope mode
  decodes the envelope and then validates and converts its `payload` to the
  handler's annotated type.

  Schema mode runs in six ordered steps:

  1. **Schema resolution.** The resource's `schema` is resolved through the
     cached `schema_dispatch()` table, which also validates the schema. Doing
     this first means a configuration error, such as a mixed-tag union, an
     untagged Struct or an `array_like` member, raises `TypeError` for every
     frame rather than surfacing only once a well-formed one arrives.
  2. **Generic decode.** A shared inspection decoder turns the frame into a
     plain JSON object. Nothing is discarded yet, so undeclared fields are
     still available to the strict decision. The decoder uses
     `float_hook=decimal.Decimal`, because a default decode parses every JSON
     float as a binary `float` and would reject a literal such as `1e400`
     that is valid for a `Decimal` or `msgspec.Raw` field. A frame that does
     not decode to an object, including one whose exponent exceeds
     `decimal.Decimal`'s limits, goes to `on_unhandled`.
  3. **Member resolution.** The object's tag field selects the schema member.
     A missing tag, a boolean tag, a tag of the wrong kind, or an unknown tag
     sends the raw frame to `on_unhandled`.
  4. **Handler selection.** The member's registered `@handles_message` handler
     is used when one exists; otherwise a conventional `on_<tag>` handler is
     looked up. The selected handler supplies the strictness the next step
     uses, so selection precedes validation. No handler sends the raw frame to
     `on_unhandled`.
  5. **Validation.** With `strict=True`, every top-level key must be a field's
     encoded wire name or the member's tag field. The check is shallow; a
     nested Struct enforces its own `forbid_unknown_fields` during conversion.
     `strict=False` skips the key check and uses lax coercion. A Struct
     declared with `forbid_unknown_fields=True` still rejects extras.
  6. **Conversion.** The original frame is decoded into the selected Struct
     with `msgspec.json.decode`, passing the handler's strictness, so
     wire-level values survive: integer mapping keys, `msgspec.Raw` JSON, and
     exact `Decimal` numbers. Keeping the generically decoded object as the
     conversion input, as a lax fallback would, degrades those values whenever
     another field needs coercion. A `ValidationError` from validation or
     conversion sends the raw frame to `on_unhandled`; a configuration
     `TypeError` propagates.

  Decoding directly into the schema union is deliberately not used: `msgspec`
  drops undeclared fields during that decode, which would let a strict handler
  run on a message that violated its contract. A schema member must be encoded
  as a JSON object, so an `array_like=True` member is rejected when the
  resource class is defined.

  Conventional `on_<tag>` handlers always validate strictly; `strict=False`
  requires the decorator form:

  ```python
  @handles_message("type", strict=False)
  async def on_type(self, ws, payload: SomeStruct) -> None: ...
  ```

#### 3.6.1. Descriptor Implementation of `handles_message`

The decorator is implemented as a descriptor so that handlers are registered
when their containing class is created:

```python
import functools
from types import MappingProxyType
import typing as typ


class _MessageHandlerDescriptor:
    """Store the original function and remember its owner class."""

    def __init__(self, msg_type: str, func: typ.Callable) -> None:
        self.msg_type = msg_type
        self.func = func
        functools.update_wrapper(self, func)
        self.owner = None
        self.name = None

    def __set_name__(self, owner: type, name: str) -> None:
        self.owner = owner
        self.name = name

        parent_registry = getattr(owner, "_message_handlers", {})
        # Each class must get its own registry; otherwise subclasses would
        # mutate the parent's handler map and cause cross-talk across the
        # hierarchy.
        registry: dict[str, typ.Callable] = dict(parent_registry)
        if self.msg_type in registry:
            raise RuntimeError(
                f"Duplicate handler for message type {self.msg_type!r} on {owner.__qualname__}"
            )
        registry[self.msg_type] = self.func
        owner._message_handlers = registry
        # Freeze the parent registry to guard against accidental mutation.
        base = owner.__bases__[0]
        if hasattr(base, "_message_handlers"):
            base._message_handlers = MappingProxyType(parent_registry)

    def __get__(self, instance: typ.Any, owner: type | None = None) -> typ.Callable:
        return self.func.__get__(instance, owner or self.owner)


def handles_message(
    msg_type: str,
) -> typ.Callable[[typ.Callable], _MessageHandlerDescriptor]:
    """Decorator factory returning the descriptor wrapper."""

    def decorator(func: typ.Callable) -> _MessageHandlerDescriptor:
        return _MessageHandlerDescriptor(msg_type, func)

    return decorator
```

### 3.7. `WebSocketConnectionManager`

The `WebSocketConnectionManager` enables server-initiated messages and manages
groups of connections through a process-local socket registry. Its
`ConnectionBackend` contract exposes live `WebSocketLike` instances and
snapshots of them, so implementations must keep that registry within the owning
process. A backend may provide alternative local storage or instrumentation; it
must never serialize, proxy or return sockets owned by a different process.
Single-process applications use the manager alone and need no broker.

- **API Design**:

  - **Awaitable Operations**: All methods that perform I/O (e.g.,
    `broadcast_to_room`, `send_to_connection`) will be coroutines (`async def`)
    and will propagate exceptions. This ensures that network failures or
    backend errors are not silent.

  - **Bounded Broadcasts**: `broadcast_to_room` accepts an optional per-send
    timeout (in seconds) to mitigate slow recipients. A value of ``0`` forces
    an immediate timeout. When individual sends fail or time out, the manager
    aggregates the exceptions, raising the original error or an
    ``ExceptionGroup`` when multiple recipients fail. Applications should
    choose a timeout aligned with their backpressure strategy (e.g., smaller
    values for large rooms paired with a retry queue).

  - **Async Iterators**: For bulk operations, the manager exposes async
    iterators, making them highly composable.

    ```python
    async for ws in conn_mgr.connections(room="general"):
        await ws.send_media(...)
    ```

#### 3.7.1. Cluster membership and fan-out

Distributed delivery uses a separate, opt-in `ClusterFanout` coordinator and
`FanoutTransport`. Each node retains its own live sockets in its local
`WebSocketConnectionManager`; the transport exchanges only node and room
identifiers, floating-point lease durations and serialized byte envelopes. A
`FanoutMessage` is JSON encoded and carries `message_id`, `origin_node`, `room`,
`payload` and `exclude`. The coordinator never obtains or proxies a remote
socket. The transport's `members()` returns node identifiers and `listen()`
yields envelopes as bytes.

The coordinator acquires one lease for each node and room while that node has
local members. It subscribes when the first local connection joins and
unsubscribes when the last leaves. On startup and heartbeat it reacquires
leases for occupied rooms. A graceful stop calls `release`; if a process
crashes, the transport expires its leases after `lease_ttl` without a
heartbeat. The default heartbeat interval is one third of `lease_ttl`. The
in-memory test transport expires leases lazily during `publish` and `members`.
Failed empty-room unsubscriptions are retried independently. While any such
unsubscribe is pending, bulk refresh is skipped so an orphan lease can expire;
occupied rooms are renewed individually. Existing local snapshots continue to
skip stale local members.

**Screen-reader caption.** Room membership is leased per node, not per
connection: the node subscribes when its first local connection joins a room
and unsubscribes only after its last local member leaves.

```mermaid
sequenceDiagram
    accTitle: Leased room membership
    accDescr {
        A local connection joins a room and is registered in the local manager.
        The coordinator subscribes the node, renews its lease with heartbeats,
        and unsubscribes when the last local member leaves.
    }
    participant Connection
    participant Fanout as ClusterFanout
    participant Manager as Local connection manager
    participant Transport as FanoutTransport
    Connection->>Fanout: add_connection(conn_id, websocket)
    Fanout->>Manager: add_connection(conn_id, websocket)
    Connection->>Fanout: join_room(conn_id, room)
    Fanout->>Manager: join_room(conn_id, room)
    Fanout->>Transport: subscribe(room, node_id, ttl)
    loop heartbeat
        Fanout->>Transport: refresh(node_id, ttl)
    end
    Connection->>Fanout: remove_connection(conn_id)
    Fanout->>Manager: remove_connection(conn_id)
    Fanout->>Transport: unsubscribe(room, node_id)
```

Applications register, join, publish and remove connections through the
coordinator. Start `fanout.run` with `WorkerController` in the application
lifespan and mount `WebSocketRouter()` so the router owns the accepted
connection's receive loop and disconnect cleanup by default. Set
`receive_loop=False` to run `on_session_start()` and then hand later receives
and cleanup to the application; the router does not call `on_disconnect()`
after a successful handoff. Node IDs and connection IDs must be unique across
the cluster. A production Redis or RabbitMQ adapter implements only
`FanoutTransport`; such an adapter is outside the scope of this release.

Delivery is best effort and not durable. There is no replay for nodes that are
down or have expired leases. Per-socket order is guaranteed only when the
transport preserves per-publisher, per-node order; there is no global order.
At-least-once transports may duplicate envelopes, and the coordinator does not
deduplicate them. `message_id` is available in the serialized envelope to
applications and transport middleware, but is not added to the WebSocket
payload. Applications that need client-side deduplication can include their own
identifier in the payload. Serialization fails before a transport call;
transport `publish` failures propagate without retry. Local send failures,
including those exceeding `send_timeout`, do not stop the listener, evict the
connection or roll back publication. Startup and listener transport failures
propagate; transient heartbeat errors are logged by exception type and retried
at the next interval.

### 3.8. Background Worker Integration via ASGI Lifespan

To manage long-running background tasks, this design eschews a bespoke registry
in favour of the standard ASGI lifespan protocol. This approach ensures that
workers are managed correctly by the ASGI server, provides fault transparency,
and simplifies the application's mental model.

#### 3.8.1. Design Objectives

1. **ASGI-Native Lifecycle**: Workers start after the application's `startup`
   event and are cancelled automatically during `shutdown`, as the ASGI
   specification intends.

2. **Explicit Wiring**: The application explicitly defines which workers to run
   and injects any dependencies directly, removing "magic" or hidden state.

   `WorkerController` does not consult `__pachinko_worker__`. Validation is
   rejected because it would break undecorated workers and contradict optional
   decoration. Auto-registration is rejected because it contradicts explicit
   wiring and the decision to avoid a bespoke worker registry.

3. **Fault Transparency**: Worker exceptions are surfaced when `stop()` runs,
   after it has gathered the worker tasks, so failures are not silent.
   Developers can opt-in to supervision for tasks that should be restarted.

4. **Framework Agnosticism**: The pattern works with any ASGI-compliant server
   (e.g., Uvicorn, Hypercorn) and in both synchronous and asynchronous Falcon
   applications.

5. **Zero Global State**: The design avoids singletons, ensuring multiple Falcon
   applications can run in the same process without interference.

#### 3.8.2. Public API: The `WorkerController`

The implementation tracks worker tasks directly. `start()` raises
`RuntimeError("WorkerController is already started")` if tasks are already
registered, then schedules each worker with the same keyword context. `stop()`
cancels every task and gathers them with
`asyncio.gather(..., return_exceptions=True)`. It selects the first
non-cancellation exception in task registration order, clears the task list,
and then re-raises that exception, leaving the controller ready to restart.

Worker cleanup happens through task cancellation, and the application lifespan
handler owns external resources. If a worker factory or task creation fails,
`start()` closes any rejected coroutine, cancels and awaits tasks already
scheduled, and resets the controller so the caller can retry. The original
startup exception is re-raised; rollback failures are attached to it as notes.

#### 3.8.3. Application Usage

Developers instantiate the `WorkerController` and register Falcon middleware
that starts it in `process_startup(scope, event)` and stops it in
`process_shutdown(scope, event)`. This uses Falcon's middleware lifecycle and
works with the production reference app.

```python
# app.py
import asyncio
import falcon.asgi
import falcon_pachinko as pachinko
from falcon_pachinko import WorkerController, worker

app = falcon.asgi.App()
conn_mgr = pachinko.install(app)


# 1. Define workers as ordinary async functions with explicit dependencies
@worker
async def announcement_worker(
    conn_mgr: pachinko.WebSocketConnectionManager,
) -> None:
    """Broadcasts a heartbeat message to all sockets every 30s."""
    while True:
        async for websocket in conn_mgr.connections():
            await websocket.send_media({"type": "ping"})
        await asyncio.sleep(30)


# 2. Bind the worker lifecycle to Falcon's middleware hooks
controller = WorkerController()


class WorkerLifecycleMiddleware:
    async def process_startup(self, scope, event):
        del scope, event
        await controller.start(announcement_worker, conn_mgr=conn_mgr)

    async def process_shutdown(self, scope, event):
        del scope, event
        await controller.stop()


app.add_middleware(WorkerLifecycleMiddleware())
```

This pattern eliminates the need for a bespoke worker registry, making the
entire process explicit and testable. Unhandled exceptions in
`announcement_worker` will propagate and terminate the server, preventing
silent failures.

#### 3.8.4. Reference Worker Delivery and Supervision Policy

The library provides no supervision, timeout, or delivery policy of its own.
`WorkerController` starts and stops tasks, and `stop()` reports a worker that
ended with an exception; retry, backoff, and failure classification belong to
the application. The reference application demonstrates one complete policy so
that the extension point is concrete rather than aspirational. Its
`announcement_worker` makes these decisions:

1. **Best-effort delivery.** An announcement is broadcast once to the room
   membership captured at broadcast time. Nothing is buffered, replayed, or
   retried, so the worker adds no durability guarantee to the feed's own.

2. **Per-recipient isolation.** The worker resolves the room once and sends to
   every recipient concurrently, applying `asyncio.wait_for` with the
   configured deadline to each send and collecting every failure before
   classifying it. A single disconnected or unresponsive recipient therefore
   cannot prevent the remaining recipients from receiving the frame.

3. **Expected failures are absorbed.** `falcon.WebSocketDisconnected` and send
   timeouts describe ordinary recipient churn, not a worker defect. Both are
   counted per affected recipient, logged at DEBUG with the affected count, and
   the consuming loop continues. Nested `BaseExceptionGroup` leaves are reduced
   to a set of outcomes for each recipient, so a recipient that reports its own
   group of expected failures stays an expected delivery failure and counts
   once. A mixed result still re-raises any unexpected failure after the
   expected ones have been counted, and non-`Exception` leaves such as
   cancellation are re-raised.

4. **Backend failures are not recipient failures.** Room membership is resolved
   through `connections()` and the same snapshot feeds every send, so there is
   no second backend snapshot taken inside a recipient-failure handler. A
   backend error while listing recipients is a defect in the worker's
   dependencies and propagates to the supervising loop instead of being
   mistaken for a recipient that stopped accepting frames.

5. **Unexpected failures restart the loop.** Any other exception is logged with
   `logger.error(..., exc_info=...)`, preserving the traceback, and the
   consuming loop restarts after a fixed `restart_delay` (one second by
   default). The delay is not a backoff: the reference application favours
   prompt recovery and leaves adaptive retry to applications that need it.

6. **The in-flight event is dropped.** When an unexpected failure occurs, the
   event already dequeued is abandoned rather than replayed. Replaying would
   require acknowledgement and deduplication semantics that the feed does not
   provide; dropping keeps the consumer simple and matches the best-effort
   contract.

7. **Shutdown remains orderly.** The inner loop does not catch
   `BaseException`, so `CancelledError` propagates and
   `WorkerController.stop()` returns cleanly during lifespan shutdown. Only
   `Exception` triggers a restart.

8. **Policy is validated at startup.** `announcement_worker` is a synchronous
   factory that validates `send_timeout` (positive and finite) and
   `restart_delay` (finite and non-negative) before returning the coroutine, so
   `WorkerController.start()` raises `ValueError` during application startup
   rather than failing on the first announcement. `send_timeout` defaults to
   5.0 seconds and `restart_delay` to 1.0 second; tests inject `sleep` to
   record the delay without waiting.

9. **Observation is optional and bounded.** The library remains
   telemetry-agnostic: it has no metrics or tracing dependency, and adding one
   would impose a backend on every application. The reference application
   instead defines an `AnnouncementObserver` protocol in
   `examples/reference_app/observability.py` and accepts one as an optional
   worker option. The default `NullAnnouncementObserver` discards every
   observation. A host adapter can emit an `announcement.consume` span around
   the wait for the next feed event, and an `announcement.deliver` span for
   every dequeued announcement. The delivery span covers the room snapshot and
   every send, so it is emitted for an empty room and for a snapshot failure.
   `announcement.queue_to_delivery` records the duration from the feed's
   enqueue timestamp to delivery completion, once per dequeued announcement,
   including an empty room or a failed delivery; it excludes idle time before
   publication. The feed and the worker share one injected
   `clock: Callable[[], float]`, defaulting to `time.monotonic`. Delivery
   failures are counted per affected recipient with the bounded outcomes
   `disconnected` and `timeout`; `announcement.events.dropped` is counted only
   after a successful dequeue whose delivery was abandoned, and
   `announcement.worker.restarts` counts loop restarts. No observation carries
   a workspace or connection identifier, payload, or exception value, and span
   exits never receive the worker's exception or traceback. Observer methods
   that raise `Exception` are isolated: a telemetry failure is logged at DEBUG
   and cannot change delivery or supervision. A clock exception, whether at
   publication or after delivery, is logged at DEBUG, yields no duration, and
   is never counted as a delivery failure or a dropped event; the announcement
   is still queued and delivered. `BaseException` subclasses, including
   cancellation, propagate and are never swallowed. The worker keeps its
   separate DEBUG messages for disconnects and timeouts and its ERROR record
   with a traceback for unexpected failures.

### 3.9. API Overview

The following table summarizes the key components of the proposed
Falcon-Pachinko API and their analogies to Falcon's HTTP mechanisms, where
applicable. This serves as a quick reference to understand the main
abstractions and their intended use. This API structure is designed to be both
powerful enough for complex applications and intuitive for developers
accustomed to Falcon.

- **Application Setup**

  - Key elements: `falcon_pachinko.install(app)`
  - Purpose: initializes shared WebSocket components such as the connection
    manager.
  - Falcon analogy: app-level extensions.

- **Route Definition**

  - Key elements: `WebSocketRouter.mount()`, `WebSocketRouter.add_route()` and
    `WebSocketRouter.attach()`
  - Purpose: maps a URI path to a `WebSocketResource`.
  - Falcon analogy: `app.add_route()`.

- **Resource Class**

  - Key elements: `falcon_pachinko.WebSocketResource`
  - Purpose: handles connections and messages for a given route.
  - Falcon analogy: Falcon HTTP `Resource`.

- **Connection Lifecycle**

  - Key elements: `on_connect()`, `on_session_start()`, `on_disconnect()`
  - Purpose: negotiate the connection, run accepted-only setup, then clean up.
  - Falcon analogy: request/response middleware.

- **Lifecycle Observability**

  - Key elements: `WebSocketRouter.lifecycle_observer` and the contracts in
    `falcon_pachinko.observability`.
  - Purpose: optional host-owned metrics and tracing with bounded labels,
    disabled by default.
  - Details: see
    [Optional lifecycle metrics and tracing](#optional-lifecycle-metrics-and-tracing).

- **Message Handling (Typed)**

  - Key elements: `@handles_message()` and `on_{type}`
  - Purpose: routes incoming JSON messages by type.
  - Falcon analogy: `on_get`, `on_post`, etc.

- **Message Handling (Generic)**

  - Key elements: `on_unhandled()`
  - Purpose: fallback for unrecognized or non-JSON messages.
  - Falcon analogy: N/A.

- **Background Worker Integration**

  - Key elements: `WorkerController`, Falcon `process_startup` and
    `process_shutdown` middleware methods
  - Purpose: manages long-running tasks within the ASGI lifecycle.
  - Falcon analogy: custom patterns.

- **Connection Management (Global)**

  - Key elements: `WebSocketConnectionManager` returned by `install()`
  - Purpose: tracks connections and enables broadcasting.
  - Falcon analogy: N/A.

## 4. Illustrative Usecase: Real-time Chat Application

To demonstrate the practical application and ergonomics of the proposed
Falcon-Pachinko extension, this section outlines its use in building a
real-time chat application.

### 4.1. Scenario Overview

The chat application will support multiple chat rooms. Users can connect to a
specific room via a WebSocket URL (e.g., `/ws/chat/{room_name}`). Once
connected, they can send messages, and these messages will be broadcast to all
other users in the same room. The application will also support presence
indications (users joining/leaving) and typing indicators.

An AsyncAPI document (used as a design artefact) would define the message
structures. For example:

- Client to Server:

  - `{"type": "clientSendMessage", "payload": {"text": "Hello everyone!"}}`

  - `{"type": "clientStartTyping"}`

  - `{"type": "clientStopTyping"}`

- Server to Client:

  - `{"type": "serverNewMessage", "payload": {"user": "Alice", "text": "Hello
    everyone!"}}`

  - `{"type": "serverUserJoined", "payload": {"user": "Bob"}}`

  - `{"type": "serverUserLeft", "payload": {"user": "Alice"}}`

  - `{"type": "serverUserTyping", "payload": {"user": "Charlie", "isTyping":
    true}}`

### 4.2. Defining the Chat WebSocket Resource

A `ChatRoomResource` class would be defined, inheriting from
`falcon_pachinko.WebSocketResource`:

```python
import falcon.asgi
from falcon_pachinko import WebSocketLike, WebSocketResource, handles_message


class ChatRoomResource(WebSocketResource):
    async def on_connect(
        self,
        req: falcon.Request,
        ws: WebSocketLike,
        room_name: str,
    ) -> bool:
        # Assume authentication middleware has set req.context.user
        self.user = req.context.get("user")
        if not self.user:
            return False  # Reject connection

        self.room_name = room_name
        return True

    async def on_session_start(self, ws: WebSocketLike) -> None:
        await self.join_room(self.room_name)
        await ws.send_media({
            "type": "serverSystemMessage",
            "payload": {
                "text": f"Welcome {self.user.name} to room '{self.room_name}'!"
            },
        })

        await self.broadcast_to_room(
            self.room_name,
            {"type": "serverUserJoined", "payload": {"user": self.user.name}},
            exclude_self=True,
        )

    @handles_message("clientSendMessage")
    async def handle_send_message(self, ws: WebSocketLike, payload: dict):
        message_text = payload.get("text", "")
        # Add validation/sanitization as needed
        await self.broadcast_to_room(
            self.room_name,
            {
                "type": "serverNewMessage",
                "payload": {
                    "user": self.user.name,
                    "text": message_text,
                },
            },
        )

    @handles_message("clientStartTyping")
    async def handle_start_typing(self, ws: WebSocketLike, payload: dict):
        await self.broadcast_to_room(
            self.room_name,
            {
                "type": "serverUserTyping",
                "payload": {
                    "user": self.user.name,
                    "isTyping": True,
                },
            },
            exclude_self=True,
        )

    @handles_message("clientStopTyping")
    async def handle_stop_typing(self, ws: WebSocketLike, payload: dict):
        await self.broadcast_to_room(
            self.room_name,
            {
                "type": "serverUserTyping",
                "payload": {
                    "user": self.user.name,
                    "isTyping": False,
                },
            },
            exclude_self=True,
        )

    async def on_disconnect(self, ws: WebSocketLike, close_code: int):
        if hasattr(self, "room_name") and hasattr(self, "user"):
            await self.broadcast_to_room(
                self.room_name,
                {"type": "serverUserLeft", "payload": {"user": self.user.name}},
                exclude_self=True,
            )
            await self.leave_room(self.room_name)
        print(
            f"User {getattr(self.user, 'name', 'Unknown')} disconnected from room"
            f" {getattr(self, 'room_name', 'N/A')} with code {close_code}"
        )

    async def on_unhandled(self, ws: WebSocketLike, message: Union[str, bytes]):
        # Fallback for messages not matching handled types or non-JSON
        print(
            "Received unhandled message from "
            f"{self.user.name} in {self.room_name}: {message}"
        )
        await ws.send_media({
            "type": "serverError",
            "payload": {"error": "Unrecognized message format or type."},
        })
```

This example demonstrates how the `WebSocketResource` streamlines the
development of a feature-rich chat application. The abstractions for room
management and typed message handling significantly reduce boilerplate code.

### 4.3. Routing and Application Setup

In the main application file:

```python
import falcon.asgi
import falcon_pachinko
import asyncio
from falcon_pachinko.workers import WorkerController

# Assuming ChatRoomResource is defined as above
# Assuming an authentication middleware `AuthMiddleware` that sets `req.context.user`

app = falcon.asgi.App(middleware=[AuthMiddleware()])
conn_mgr = falcon_pachinko.install(app)

# Mount and attach the WebSocket router
router = falcon_pachinko.WebSocketRouter()
router.add_route("/chat/{room_name}", ChatRoomResource)
router.mount("/ws")
router.attach(app)


# Define a background worker
async def system_announcement_worker(
    conn_mgr: falcon_pachinko.WebSocketConnectionManager,
) -> None:
    while True:
        await asyncio.sleep(3600)  # Every hour
        announcement_text = "System maintenance is scheduled for 2 AM UTC."
        chat_room_ids = await conn_mgr.get_rooms_by_prefix("chat_")
        for room_id in chat_room_ids:
            await conn_mgr.broadcast_to_room(
                room_id,
                {
                    "type": "serverSystemAnnouncement",
                    "payload": {"text": announcement_text},
                },
            )


# Manage the worker through Falcon's middleware lifecycle
controller = WorkerController()


class WorkerLifecycleMiddleware:
    async def process_startup(self, scope, event):
        del scope, event
        await controller.start(system_announcement_worker, conn_mgr=conn_mgr)

    async def process_shutdown(self, scope, event):
        del scope, event
        await controller.stop()


app.add_middleware(WorkerLifecycleMiddleware())
```

### 4.4. Client-Side Interaction (Conceptual)

A JavaScript client would interact as follows:

1. **Connect**:
  `const socket = new WebSocket("wss://example.com/ws/chat/general");`

2. **Send Messages**:

   ```javascript
   socket.send(JSON.stringify({type: "clientSendMessage", payload: {text: "Hi there!"}}));
   socket.send(JSON.stringify({type: "clientStartTyping"}));


   ```

3. **Receive Messages**:

   ```javascript
   socket.onmessage = function(event) {
       const message = JSON.parse(event.data);
       switch(message.type) {
           case "serverNewMessage":
               // Display message.payload.user and message.payload.text
               break;
           case "serverUserJoined":
               // Update user list with message.payload.user
               break;
           // Handle other message types...
       }
   };


   ```

This illustrative use case shows how Falcon-Pachinko can provide a
comprehensive and developer-friendly solution for building real-time
applications on Falcon.

## 5. Advanced Proposal: Composable and Schema-Driven WebSocket Routing

Building upon the foundational concepts outlined above, this section details a
more advanced, composable architecture for WebSocket handling. This evolved
design introduces a dedicated `WebSocketRouter`, support for nested resources,
and a high-performance, schema-driven message dispatch mechanism. Its primary
goal is to achieve true ergonomic parity with Falcon's acclaimed HTTP routing
while enabling highly structured, maintainable, and performant real-time
applications.

The following diagram provides a high-level overview of the main classes and
their relationships within this advanced proposal.

```mermaid
classDiagram
    class App {
        +add_route(path, resource)
    }
    class WebSocketRouter {
        <<Falcon Resource>>
        +on_websocket(req, ws)
        +add_route(path, resource_cls, *args, **kwargs)
        +url_for(name, **params)
    }
    class WebSocketResource {
        +schema: TaggedUnion
        +state: dict
        +on_<tag>()
        +on_unhandled()
        +on_connect()
        +on_disconnect()
    }
    class TaggedUnion {
        <<msgspec tagged union>>
    }
    App "1" --o "*" WebSocketRouter : mounts
    WebSocketRouter "1" --o "*" WebSocketResource : routes
    WebSocketResource ..> TaggedUnion : uses for schema

```

### 5.1. The `WebSocketRouter` as a Composable Falcon Resource

To provide a cleaner separation of concerns and a more powerful, composable
API, this proposal treats the `WebSocketRouter` as a standard Falcon resource.
This allows routers to be mounted on the main application, enabling the
creation of modular, hierarchical WebSocket APIs.

#### 5.1.1. Mounting the Router

Instead of assigning a router to a special application attribute, mount its
paths and then attach it to Falcon. This installs an exact route and a
descendant catch-all route in Falcon's routing tree, then configures the
application's shared WebSocket media handlers to preserve raw inbound frames.
The compatibility form `router.attach(app, prefix)` performs both steps.

```python
import falcon.asgi
from falcon_pachinko.router import WebSocketRouter  # New component

app = falcon.asgi.App()
chat_router = WebSocketRouter()

# mount() compiles paths; attach() registers the exact and catch-all routes.
chat_router.mount("/ws/chat")
chat_router.attach(app)
```

This creates a clean architectural boundary and leverages Falcon's existing,
well-understood routing mechanism for composition.

#### 5.1.2. `add_route` API, Factories, and URL Reversal

The `WebSocketRouter` features its own `add_route()` method for defining
sub-routes. These paths are *relative* to the router's mount point.

- **Resource Factories**: To mirror Falcon's flexibility, `add_route` will
  accept not only `WebSocketResource` subclasses but also **callable
  factories**. A factory is any callable that accepts the same arguments as a
  resource's constructor and returns a resource instance. This keeps the
  barrier to entry low for simple, functional use cases.

- **Resource Initialization**: The method accepts `*args` and `**kwargs` to be
  passed to the resource's constructor (or factory), allowing for
  route-specific configuration.

- **URL Reversal**: To discourage hard-coding paths, the router will provide a
  `url_for(name, **params)` helper to generate URLs for its routes, similar to
  other modern web frameworks.

```python
# Continuing the previous example:
chat_router = WebSocketRouter(name="chat")  # Give the router a name for reversal

# Add a route to the router, giving it a name for url_for.
chat_router.add_route("/{room_id}", ChatResource, name="room", history_size=100)

chat_router.mount("/ws/chat")
chat_router.attach(app)

# Generate a URL:
# url = app.url_for('chat:room', room_id='general') # Hypothetical top-level reversal
# -> '/ws/chat/general'
```

The router is responsible for matching the incoming connection URI against its
registered routes, parsing any path parameters (like `{room_id}`),
instantiating the correct `WebSocketResource` with its specific initialization
arguments, and handing off control of the connection.

**Current URI-template contract:** Full, prefix, and nested route matchers use
the shared compiler, which escapes literal text and validates unique Python
identifier placeholders before registration. Parameters capture non-empty path
segments; malformed templates fail during registration. Route matching emits no
diagnostics from request paths or payloads, so the payload-safe diagnostic
helpers used by message dispatch and hooks do not belong in the matcher.

#### 5.1.3. Router Flow and Structure

The diagrams below illustrate the flow of a WebSocket connection through the
router and the relationships between the main classes.

The router-owned receive path accepts approved connections and runs the selected
`WebSocketSession`; manual callers can negotiate and manage that session
explicitly.

```mermaid
sequenceDiagram
    participant Client
    participant FalconApp
    participant WebSocketRouter
    participant WebSocketResource

    Client->>FalconApp: Initiate WebSocket connection (URL)
    FalconApp->>WebSocketRouter: on_websocket(req, ws)
    WebSocketRouter->>WebSocketRouter: Validate mount prefix
    WebSocketRouter->>WebSocketRouter: Match path against a route's prefix
    WebSocketRouter->>WebSocketResource: Instantiate resource from factory
    WebSocketRouter->>WebSocketResource: Resolve subroutes (consume remaining path)
    WebSocketRouter->>WebSocketRouter: Run before_connect hooks
    WebSocketRouter->>WebSocketResource: on_connect(req, ws, **params)
    WebSocketRouter->>WebSocketRouter: Run after_connect hooks
    alt on_connect returns False
        WebSocketRouter->>Client: Close WebSocket
    else on_connect returns True
        WebSocketRouter->>Client: Accept WebSocket
        WebSocketRouter->>WebSocketResource: on_session_start(ws)
        loop while the session is open
            Client->>WebSocketRouter: TEXT or BINARY frame
            WebSocketRouter->>WebSocketRouter: receive_media()
            WebSocketRouter->>WebSocketResource: dispatch(ws, raw_frame)
            WebSocketResource-->>Client: optional response
        end
        alt Unexpected receive or dispatch exception
            opt Accepted transport remains open without a selected code
                WebSocketRouter->>Client: Best-effort close with 1011
            end
        else Cancellation
            opt Accepted transport remains open without a selected code
                WebSocketRouter->>Client: Best-effort close with 1001
            end
        end
        WebSocketRouter->>WebSocketRouter: Shielded before_disconnect hooks
        WebSocketRouter->>WebSocketResource: Shielded on_disconnect(effective code)
    end
```

With `receive_loop=True`, the router owns an established session through
cleanup. With `receive_loop=False`, the automatic `on_websocket()` path runs
`on_session_start()` after acceptance, then hands later receives and cleanup to
the application without a later router `on_disconnect()` callback. If startup
fails or closes the socket, normal router cleanup still applies. Falcon's
reported disconnect code is passed to `on_disconnect`; absent a code, the
effective code is `1006`. A server-initiated `ws.close(code)` sends that code
to the peer; cleanup uses the disconnect code Falcon reports to the router.
Cancellation preserves an already selected or reported code; otherwise it
selects `1001` and attempts a best-effort close if the accepted transport
remains open. Shielded cleanup continues through each disconnect stage once,
even if the caller is cancelled again. An unexpected ordinary failure triggers
a best-effort `1011` close and reports `1011`. Cleanup runs in a shielded task
without a timeout, so `on_disconnect` must terminate. The router invokes
`before_disconnect` before `on_disconnect` and prevents new receive or dispatch
hooks once disconnect begins.

A lone session or cleanup failure is re-raised unchanged. Multiple ordinary
failures are grouped in an `ExceptionGroup`, with the primary session failure
first. Cancellation remains a bare `CancelledError`; cleanup failures that
cannot be grouped with cancellation are reported through the running loop's
exception handler. Membership added after transport acceptance, normally in
`on_session_start`, can then be removed by `on_disconnect`. State changes made
before acceptance, such as in `on_connect`, need application-owned rollback if
negotiation fails because pre-acceptance failures do not invoke `on_disconnect`.

```mermaid
erDiagram
    WEBSOCKETROUTER ||--o{ ROUTE : registers
    ROUTE {
        string path
        regex pattern
        callable factory
    }
    WEBSOCKETROUTER {
        string name
        dict names
    }
    ROUTE }o--|| WEBSOCKETRESOURCE : instantiates
    WEBSOCKETRESOURCE {
        method on_connect
    }
```

<!-- markdownlint-disable MD013 -->

```mermaid
classDiagram
    class WebSocketRouter {
        - _raw: list[_RawRoute]
        - _routes: list[_CompiledRoute]
        - _names: dict[str, str]
        - name: str | None
        + __init__(name: str | None = None)
        + add_route(path: str, resource: type[WebSocketResource] | Callable[..., WebSocketResource], *init_args: object, name: str | None = None, **init_kwargs: object)
        + url_for(name: str, **params: object) str
        + on_websocket(req: falcon.Request, ws: WebSocketLike)
    }
    class WebSocketResource {
        + on_connect(req: falcon.Request, ws: WebSocketLike, **params)
    }
    class WebSocketLike
    class falcon.Request

    WebSocketRouter --> WebSocketResource : creates
    WebSocketRouter ..> WebSocketLike : uses
    WebSocketRouter ..> falcon.Request : uses
    WebSocketResource ..> WebSocketLike : uses
    WebSocketResource ..> falcon.Request : uses

```

<!-- markdownlint-enable MD013 -->

### 5.2. Composable Architecture: Nested Resources

To facilitate the creation of modular and hierarchical applications, this
design introduces the concept of nested resources via an `add_subroute` method
on a resource instance. This allows developers to organize complex, related
functionality into distinct, reusable classes.

#### 5.2.1. The `add_subroute` Mechanism

A parent resource can mount a sub-resource at a relative path, promoting a
logical code hierarchy.

```python
# --- In project_resource.py ---
class ProjectResource(WebSocketResource):
    def __init__(self, req, ws, project_id: str):
        super().__init__(req, ws)
        # ... project-specific setup using project_id ...

        # Mount sub-resources
        self.add_subroute("tasks", TasksResource)
        self.add_subroute("files", FilesResource)


# --- In the main application ---
# This assumes a router is already defined.
router.add_route("/projects/{project_id}", ProjectResource)

# A connection to "wss://.../projects/123/tasks" would be handled
# by an instance of TasksResource, with the context of project "123".
```

#### 5.2.2. Path Composition and State Management

The `WebSocketRouter` must resolve these composite paths. A trie (prefix tree)
is the natural data structure for this task. When resolving a path like
`/projects/123/tasks`, the router would first match `/projects/{project_id}`
and instantiate `ProjectResource`, passing it the `project_id`. The
`ProjectResource` constructor would then call `add_subroute`, registering
`TasksResource`. The router would then match the `tasks` segment and instantiate
`TasksResource`.

A critical aspect is **context passing**. The router must facilitate passing
state from parent to child. A robust implementation would involve the router
instantiating the entire resource chain, allowing parent resources to pass
relevant state (or `self`) into the constructors of their children.

```mermaid
sequenceDiagram
    participant Client
    participant FalconRequest as Falcon Request
    participant WebSocketRouter
    participant ResourceFactory

    Client->>FalconRequest: Initiates WebSocket request
    FalconRequest->>WebSocketRouter: on_websocket(req, ws)
    WebSocketRouter->>WebSocketRouter: Check req.path_template == _mount_prefix
    WebSocketRouter->>WebSocketRouter: Match path against compiled routes
    alt Match found
        WebSocketRouter->>ResourceFactory: Instantiate resource
        ResourceFactory-->>WebSocketRouter: Resource instance
        WebSocketRouter->>ResourceFactory: Call resource handler
    else No match
        WebSocketRouter->>FalconRequest: Raise 404
    end
```

#### 5.2.3. Context-Passing for Nested Resources

Explicit context handoff keeps nested resources predictable and mirrors
Falcon's philosophy of avoiding hidden state. Each parent resource controls
what data flows to its children, allowing shared state without resorting to
globals.

1. **Per-resource context provider**

   Add an overridable `get_child_context()` method to `WebSocketResource`. The
   router calls this hook after instantiating the parent to obtain keyword
   arguments for the next child. The default implementation returns `{}`, so
   resources opt in to sharing.

   ```python
   def get_child_context(self) -> dict[str, object]:
       """Return kwargs to be forwarded to the immediate child resource."""
       return {}
   ```

   A concrete signature signals that callers can rely on a plain dict and keeps
   the hook symmetric with Falcon's HTTP-style `get_child_scope()` patterns.

2. **Shared state object**

   Pass the same connection-scoped `state` proxy down the chain. The router sets
   `child.state = parent.state` unless the parent supplies an alternative via
   `get_child_context()`.

3. **Router chain instantiation**

   For each path segment the router will:

   - Instantiate the parent with path parameters and static init args.
   - Invoke `get_child_context()` to obtain context for the child.
   - Instantiate the child, merging path params with the context
     kwargs.
   - Propagate the shared `state` proxy.

4. **Convenience API**

   `add_subroute()` records the child factory along with any static
   positional/keyword args and retains a reference to the parent. This enables
   the router to look up subroutes while composing the resource chain.

5. **Testing and docs**

   Provide examples where a parent loads a `project` object and injects it into
   `TasksResource`, verifying that the child receives the object and both
   modify the shared `state`.

   The relationships and runtime behaviour are illustrated below.

   ```mermaid
   classDiagram
       class WebSocketResource {
           +get_child_context() kwargs
           state
       }
       class WebSocketRouter {
           +instantiate_resource_chain(path_segments, path_params, static_args)
           +add_subroute(child_factory, *args, **kwargs)
       }
       WebSocketResource <|-- ParentResource
       WebSocketResource <|-- ChildResource
       WebSocketRouter o-- WebSocketResource : instantiates
       ParentResource o-- ChildResource : add_subroute
       ParentResource --> ChildResource : get_child_context()
       ParentResource --> ChildResource : state (shared)
   ```

   ```mermaid
   sequenceDiagram
       participant Router as WebSocketRouter
       participant Parent as ParentResource
       participant Child as ChildResource
       Router->>Parent: Instantiate with path params, static args
       Router->>Parent: get_child_context()
       Parent-->>Router: context kwargs
       Router->>Child: Instantiate with path params + context kwargs
       Router->>Child: Set child.state = parent.state (unless overridden)
   ```

### 5.3. High-Performance Schema-Driven Dispatch with `msgspec`

This proposal elevates the dispatch mechanism using `msgspec` and its support
for tagged unions. This moves from simple dispatch to a declarative,
schema-driven approach.

#### 5.3.1. Declaring Message Schemas

A resource defines its message schema using a `typ.Union` of `ms.Struct` types,
where each `Struct` represents a distinct message.

```python
import msgspec as ms
import typing as typ


# Define individual message structures
class Join(ms.Struct, tag="join"):
    room: str


class SendMessage(ms.Struct, tag="sendMessage"):  # Note CamelCase tag
    text: str


# Create a tagged union of all possible messages
MessageUnion = typ.Union[Join, SendMessage]


class ChatResource(WebSocketResource):
    # Associate the schema with the resource
    schema = MessageUnion

    # Handler by decorator (canonical) for tag='join'
    @handles_message("join")
    async def on_join(self, ws, msg: Join):
        print(f"Joining room: {msg.room}")

    # Handler by convention (convenience) for tag='sendMessage'
    # The framework converts 'sendMessage' to 'on_send_message'
    async def on_send_message(self, ws, msg: SendMessage):
        print(f"Message received: {msg.text}")
```

#### 5.3.2. Automated Dispatch Logic

By default, `WebSocketRouter` owns the receive loop for each accepted
connection. Its session driver calls `receive_media()` and awaits
`WebSocketResource.dispatch()` for each value before receiving the next one. Set
`receive_loop=False` to run `on_session_start()` after acceptance, then hand
subsequent reception and cleanup to the application. Manual callers can retain
the accepted session returned by `WebSocketRouter.negotiate()` and manage
startup and dispatch explicitly.

Falcon may decode media before `receive_media()` returns it, so the receive
loop does not by itself guarantee exact raw frames. `attach()` enables raw
input automatically. For manually mounted routers or other Falcon WebSocket
routes, call `configure_raw_frame_media(app)` before Falcon constructs
WebSockets. Either setup path is app-wide and preserves the configured outgoing
serializers for both frame types. The native adapter preserves text and binary
payloads before media decoding, so malformed JSON reaches `on_unhandled()`;
injected transports retain the `receive_media()` adapter and encode other
values as JSON.

The resource's dispatch method performs these steps:

1. Resolve the resource's schema through the cached `SchemaDispatch` table,
   which validates it first. A configuration `TypeError` propagates for every
   frame, good or bad.

2. Decode the received raw message with the shared inspection decoder into a
   plain JSON object. Nothing is discarded yet, so undeclared fields are still
   available to the strict decision.

3. Resolve the schema member from the object's tag field. A missing, wrongly
   typed or unknown tag sends the raw frame to `on_unhandled`.

4. Find a handler registered with `@handles_message` for that tag. If not found,
   attempt to find a handler by the `on_{tag}` naming convention. No handler
   sends the raw frame to `on_unhandled`.

5. With a strict handler, compare the object's top-level keys with the member's
   encoded wire names plus its tag field. An undeclared key sends the raw frame
   to `on_unhandled`.

6. Decode the original frame into the resolved `Struct` with
   `msgspec.json.decode`, passing the handler's strictness so wire-level values
   survive. A conversion `ValidationError` sends the raw frame to
   `on_unhandled`.

7. Invoke the handler, e.g., `await self.on_send_message(ws, msg)`.

Decoding straight into `self.schema` is deliberately not used: `msgspec` would
discard undeclared fields before the strict decision and select the member
itself, which leaves a strict handler able to receive a message that violated
its no-extra-fields contract.

This schema-driven dispatch keeps message validation and handler selection in
the resource, separate from the transport receive loop owned by the router's
accepted session.

#### 5.3.3. Error Handling

The framework must gracefully handle dispatch errors. Framework-generated
validation errors and diagnostics omit payload values by default and report
bounded structural metadata, such as invalid field names, expected types, and
frame kind and length. This follows the payload-omission policy described in
[PR #143](https://github.com/leynos/falcon-pachinko/pull/143), which proposes
RFC 0001 and ADR 0007. Application hooks can still read raw frames and remain a
trusted boundary.

- During decoding and payload validation, the dispatcher routes
  `DecodeError` and `ValidationError` failures to `on_unhandled`. The stable
  package import `falcon_pachinko.utils.ValidationError` is the same class as
  `msgspec.ValidationError`. When enabled, the router-owned session driver
  delegates to that dispatcher and does not translate its errors; exceptions
  raised by message handlers therefore reach the session's 1011 close-and-
  propagate policy.

- If a message has a valid tag that does not correspond to any registered
  handler, the `on_unhandled(self, req, ws, msg)` fallback method on the base
  resource should be called.

### 5.4. A Multi-Tiered Middleware and Hook System

To handle cross-cutting concerns like authentication, logging, and metrics, a
flexible, multi-layered hook system is proposed.

#### 5.4.1. Global and Per-Resource Hooks

- **Global Hooks:** Registered on the `WebSocketRouter` (`router.global_hooks`),
  these apply to every connection handled by that router. They are ideal for
  universal concerns like authentication or establishing database connections.

- **Per-Resource Hooks:** Registered on a `WebSocketResource` class
  (`resource.hooks`), these apply only to that resource and any of its
  sub-resources. This allows for specific logic, such as permissions checks for
  a particular channel.

#### 5.4.2. Lifecycle Events and Execution Order

The hooks correspond to the WebSocket lifecycle: `before_connect`,
`after_connect`, `before_receive`, `after_receive`, and `before_disconnect`.
The execution order follows a layered, "onion-style" model for any given event,
as illustrated below.

```mermaid
flowchart TD
    A[WebSocket Event] --> B[Global Hook]
    B --> C[Resource Hook]
    C --> D[Handler Logic]
    D --> E[After Hooks]
    E --> F[Cleanup/Error Handling]

```

The specific sequence is as follows:

1. Global `before_*` hook(s)

2. Parent Resource `before_*` hook(s) (if nested)

3. Resource-specific `before_*` hook(s)

4. The core handler logic (e.g., `on_connect` or an `on_<tag>` message handler)

5. Resource-specific `after_*` hook(s)

6. Parent Resource `after_*` hook(s) (if nested)

7. Global `after_*` hook(s)

This provides maximum control, allowing outer layers to act as setup/teardown
guards for inner layers. An exception in a `before_*` hook should terminate the
connection attempt immediately.

By default, the router accepts the connection before starting its single inline
receive loop. It passes each text or binary frame to the selected resource's
dispatcher and waits for that dispatch to finish before receiving the next
frame. The loop creates no task per frame. Set `receive_loop=False` to run
`on_session_start()` and then hand subsequent reception and cleanup to the
application. A successful handoff ends router cleanup ownership, so later
application-owned closure does not invoke the router's disconnect hooks. A
normal peer close on a router-owned session runs `before_disconnect` hooks and
attempts `on_disconnect` once; a missing peer close code maps to 1006.
Cancellation preserves an already selected or reported close code; otherwise it
selects 1001 and attempts a best-effort close on the accepted transport.
Shielded cleanup runs each disconnect stage once and propagates cancellation.
An unexpected receive or handler exception closes with 1011, runs best-effort
cleanup, and propagates the original exception. Failure before acceptance
completes attempts a code-1000 handshake close and does not call
`on_disconnect()`. Returning normally from `on_unhandled` leaves the session
open. Manual negotiation returns a `WebSocketSession` after acceptance but
before `on_session_start()`; `aclose()` waits without a timeout if `run()` is
active, so bounded shutdown requires cancelling and awaiting that run task.

```mermaid
stateDiagram-v2
    accTitle: WebSocket session state transitions
    accDescr: Negotiation accepts or rejects. Active dispatches until close, error, or cancellation; cleanup follows.
    [*] --> Negotiating
    Negotiating --> Rejected: on_connect returns False
    Negotiating --> Active: accept()
    Active --> Active: receive_media() / dispatch()
    Active --> Closing: WebSocketDisconnected
    Active --> Failed: receive or handler exception
    Active --> Cancelled: task cancellation
    Closing --> Disconnected: before_disconnect / on_disconnect
    Failed --> Disconnected: close(1011) / best-effort cleanup
    Cancelled --> Disconnected: close(1001) / on_disconnect(1001)
    Rejected --> [*]
    Disconnected --> [*]
```

Figure 5.4.2a. WebSocket session states from negotiation and dispatch through
peer closure, failure, or cancellation cleanup.

```mermaid
sequenceDiagram
    accTitle: WebSocket session message sequence
    accDescr: Router accepts, dispatches frames in order, may reply, then runs disconnect hooks and on_disconnect.
    participant Client
    participant WebSocketRouter
    participant WebSocketResource
    participant Hooks

    Client->>WebSocketRouter: WebSocket connection
    WebSocketRouter->>WebSocketResource: on_connect(req, ws, params)
    WebSocketRouter->>Hooks: after_connect
    WebSocketRouter->>Client: accept()
    loop Until peer disconnects
        Client->>WebSocketRouter: TEXT or BINARY frame
        WebSocketRouter->>WebSocketRouter: receive_media()
        WebSocketRouter->>WebSocketResource: dispatch(ws, raw_frame)
        WebSocketResource-->>Client: Optional reply
    end
    WebSocketRouter->>Hooks: before_disconnect
    WebSocketRouter->>WebSocketResource: on_disconnect(ws, peer_code)
```

Figure 5.4.2b. The router accepts the connection, dispatches each client frame
sequentially, and runs disconnect hooks before the resource callback.

Route matching and message policy remain in their shared boundaries: the router
uses the URI-template compiler, and the session passes each accepted frame to
`WebSocketResource.dispatch()`. This keeps route safety, schema and tag
validation, and diagnostic handling out of the transport loop.

### 5.5. Architectural Implications

#### 5.5.1. Stateful Per-Connection Resources and Dependency Injection

This design solidifies the paradigm of a **stateful, per-connection resource
instance**, a shift from Falcon's traditional stateless HTTP model. The
resource instance itself becomes the container for connection-specific state.
This raises a critical architectural question: how do these ephemeral resource
instances get access to long-lived, shared services (like database connection
pools)?

To keep the solution Falcon-idiomatic and testable, we adopt an explicit
**router-level resource factory** strategy. Rather than hiding DI concerns
behind global registries or magical decorators, the router gains an optional
`resource_factory` callable that participates in every instantiation.

##### Problem Statement and Goals

`WebSocketResource` instances are short-lived by design—they exist for the
duration of a single connection. They frequently require access to long-lived
services (database pools, metrics clients, configuration providers) that should
be created once per process. The DI approach must therefore:

- Make dependencies explicit at the resource boundary.
- Allow the application to decide how shared services are created and reused.
- Support simple manual factories as well as full-featured DI containers.
- Remain easy to override in tests by providing alternate factories.

##### Router-Level Resource Factory

`WebSocketRouter.__init__` accepts an optional `resource_factory` argument.
When omitted, the router preserves the current behaviour—calling the per-route
factory captured by `add_route()` with no extra indirection. When provided, the
callable receives that per-route factory (typically a `functools.partial`
wrapping the resource class and static `init_args`) and returns a fully
constructed `WebSocketResource` instance. This indirection allows the
application to inspect the resource signature, resolve dependencies from a DI
container, merge them with static route configuration, and return the
constructed instance. The public :class:`ResourceFactory` type alias documents
the expected call signature for these factories so applications can annotate
their DI hooks consistently.

```python
from falcon_pachinko.router import ResourceFactory


class WebSocketRouter:
    def __init__(
        self,
        *,
        resource_factory: ResourceFactory | None = None,
        ...,
    ):
        self._resource_factory = resource_factory or (lambda factory: factory())

    async def _instantiate_resource(
        self,
        route_factory: Callable[..., WebSocketResource],
        ws: WebSocketLike,
    ) -> WebSocketResource:
        try:
            return self._resource_factory(route_factory)
        except Exception as exc:
            await ws.close()
            exc._pachinko_factory_closed = True
            raise
```

##### Example Container Integration

Applications can wire a custom container by passing the resolver to the router.
The library ships with a small helper, ``falcon_pachinko.di.ServiceContainer``,
that demonstrates one possible integration:

```python
from falcon_pachinko.di import ServiceContainer

container = ServiceContainer()
router = WebSocketRouter(resource_factory=container.create_resource)

router.add_route(
    "/{room_id}",
    ChatResource,
    history_size=100,
)
```

`ServiceContainer.create_resource()` receives the partial generated by
`add_route()`, inspects the target class, and injects dependencies (for example
`db` or `analytics` attributes on the container) before instantiating the
resource. Internally the helper caches each computed `inspect.Signature` in the
private ``_signature_cache`` mapping so repeated instantiation does not redo
reflection. Should a dependency be missing, `ServiceContainer.resolve()` raises
``ServiceNotFoundError`` (a ``LookupError`` subclass) to make failures
explicit. Because the router delegates instantiation, unit tests can supply a
lightweight factory that injects mocks, while production code can reuse
existing DI infrastructure.

##### Component Relationships

The following class diagram illustrates how the sample `ServiceContainer`
coordinates dependency injection for both HTTP and WebSocket endpoints in the
random status example:

```mermaid
classDiagram
    class ServiceContainer {
        -_services: dict[str, object]
        +register(name: str, value: object)
        +resolve(name: str) -> object
        +create_resource(route_factory: Callable[..., WebSocketResource]) -> WebSocketResource
    }
    class StatusResource {
        -_conn_mgr: WebSocketConnectionManager
        -_db: aiosqlite.Connection
        -_conn_id: str | None
        +__init__(conn_mgr: WebSocketConnectionManager, db: aiosqlite.Connection)
        +on_connect(ws: WebSocketLike)
        +on_disconnect(ws: WebSocketLike, close_code: int)
        +update_status(ws: WebSocketLike, payload: StatusPayload)
    }
    class StatusEndpoint {
        -_container: ServiceContainer
        +__init__(container: ServiceContainer)
        +on_get(req: falcon.Request, resp: falcon.Response)
    }
    ServiceContainer --> StatusEndpoint : provides dependencies
    ServiceContainer --> StatusResource : provides dependencies
    StatusEndpoint --> ServiceContainer : resolves 'db'
    StatusResource --> WebSocketConnectionManager
    StatusResource --> aiosqlite.Connection
```

The comprehensive reference application under ``examples/reference_app`` builds
on this pattern to exercise every advanced feature in one place. Its router is
mounted at ``/ws`` and instantiates ``WorkspaceResource`` → ``ProjectResource``
→ ``TaskStreamResource`` chains through the shared `ServiceContainer`, allowing
hooks to seed per-connection state while message handlers rely on schema-driven
dispatch. After acceptance, `on_session_start()` registers the socket and sends
`session.ready`; the same container also wires the announcement worker and HTTP
helpers, providing a concrete illustration of the stateful, per-connection
resources described in §5.5.1.

The reference application under ``examples/reference_app`` builds on this
pattern to exercise nested resources, hooks, dependency injection,
schema-driven dispatch, a lifespan worker, and connection management through a
live Falcon ASGI responder. Its router is mounted at ``/ws`` and instantiates
``WorkspaceResource`` → ``ProjectResource`` → ``TaskStreamResource`` through
the shared `ServiceContainer`. `on_session_start()` registers the accepted
socket and sends `session.ready`; the router's shared session driver receives
and dispatches the subsequent frames. The `LiveWebSocketServer` acceptance
scenario verifies the nested authenticated `task.add` journey, worker
broadcast, audit events, and cleanup through a real WebSocket client. The
implementation uses the shared session driver and public `LiveWebSocketServer`
harness.

##### Usage Patterns

Practical usage of the resource-factory pattern falls into two complementary
scenarios:

1. **Application wiring.** The `examples/random_status/server.py` module keeps
   its compatibility API and remains unchanged. For current applications, the
   reference app demonstrates a shared `ServiceContainer` that registers
   process-wide dependencies and supplies resources through
   `WebSocketRouter(resource_factory=...)`. Mount the router with
   `router.mount(prefix)` and attach it with `router.attach(app)`; no endpoint
   wrapper is needed. Both WebSocket resources and regular HTTP endpoints can
   resolve dependencies from the same container.

2. **Test-specific factories.** Behavioural and unit tests use lightweight
   factories to inject fakes without bootstrapping the full container. The
   `falcon_pachinko.unittests.resource_factories.resource_factory()` helper
   returns a callable compatible with `WebSocketRouter` that simply merges a
   provided dependency into the stored partial's kwargs. Tests can therefore
   inject spies or mock services while still exercising the router's lifecycle
   exactly as production code would.

Both patterns emphasize explicit construction and keep the dependency graph
outside the framework core, maintaining Falcon's principle of explicitness.

##### Benefits

- **Decoupling:** Resource classes simply declare constructor arguments—the
  router decides how those arguments are provided.
- **Flexibility:** Any DI approach (manual factories, dataclass-style wiring,
  external containers such as `dependency-injector`) can participate without
  additional framework support.
- **Testability:** Tests provide bespoke factories to inject fakes or spies.
- **Backward Compatibility:** Existing codebases that rely solely on
  `add_route()` behaviour require no changes because the default factory still
  calls the stored partial directly.

#### 5.5.2. Enabling a "Schema-First" Workflow

The combination of AsyncAPI-aligned routing and `msgspec` schemas enables a
powerful **"Schema-First"** development workflow. Teams can define their API
contract in an `asyncapi.yaml` file, use tooling to generate `msgspec.Struct`
classes and resource skeletons, and then implement the business logic. The
framework, at runtime, uses these same schemas to enforce the contract,
preventing drift between implementation and documentation. This is a
significant strategic advantage.

## 6. Future Considerations and Potential Enhancements

While the proposed design addresses the core requirements, several areas could
be explored for future enhancements to further increase the library's power and
flexibility.

### 6.1. Advanced Subprotocol Handling

The current design focuses on basic subprotocol acceptance via the
`falcon.asgi.WebSocket.accept(subprotocol=...)` method, which could be exposed
in `on_connect`. Future versions could explore more structured ways to handle
different subprotocols, perhaps allowing `WebSocketResource` subclasses to
specialize in particular subprotocols or offering mechanisms to select a
handler based on the negotiated subprotocol.

### 6.2. Compression Extensions

Investigating support for WebSocket compression extensions (RFC 7692, e.g.,
`permessage-deflate`) could improve bandwidth efficiency. Falcon's
`WebSocket.accept()` method does not currently list explicit parameters for
negotiating compression extensions.[^2] This would likely depend on the
capabilities of the underlying ASGI server (e.g., Uvicorn, Daphne) and might
require lower-level access to the ASGI connection scope or specific ASGI
extensions.

### 6.3. Enhanced Connection Grouping and Targeting

The `WebSocketConnectionManager` currently proposes room-based grouping. More
sophisticated targeting mechanisms could be added, such as:

- Targeting all connections belonging to a specific authenticated user ID
  (across multiple devices/tabs).

- Allowing connections to be tagged with arbitrary labels for flexible group
  definitions. This would likely involve a more complex internal structure for
  the `WebSocketConnectionManager`.

### 6.4. Scalability for Distributed Systems

`WebSocketConnectionManager` and its `ConnectionBackend` are process-local
socket registries. Their snapshots contain live objects owned by the current
ASGI process, so storing them in Redis or returning remote socket proxies is
not a supported clustering design. Keep a local manager on each node and add
`ClusterFanout` with a `FanoutTransport` when cross-node room delivery is
needed. The transport carries serializable room and node membership plus
JSON-encoded `FanoutMessage` envelopes as bytes; the receiving coordinator
resolves each room against its own local registry and sends to its own sockets.

Membership is leased per node and room. The coordinator subscribes on the first
local join, unsubscribes on the last local leave, and releases all node leases
at graceful shutdown. A crashed node's membership expires after `lease_ttl`
without a heartbeat; the default heartbeat interval is `lease_ttl / 3`. The
in-memory test adapter expires leases lazily during `publish` and `members`.
Failed unsubscribe cleanup is retried separately, while occupied rooms continue
to be renewed individually. Local snapshots continue to skip stale local
members.

Run the coordinator's receive loop through `WorkerController` in the ASGI
lifespan. `WebSocketRouter(receive_loop=True)` keeps accepted connections open,
dispatches received frames and calls `on_disconnect` once when that session
ends. Single-process deployments need neither the coordinator nor a broker.

**Screen-reader caption.** With `receive_loop=True`, the router accepts the
connection after `on_connect` approves it, dispatches incoming frames in order,
then calls `on_disconnect` once when the peer disconnects.

```mermaid
sequenceDiagram
    accTitle: Router session cleanup
    accDescr {
        The client connects and receives approval from the resource. The router
        accepts the socket, dispatches ordered frames, and calls on_disconnect
        with the close code after WebSocketDisconnected.
    }
    participant Client
    participant Router as WebSocketRouter
    participant Resource as WebSocketResource
    participant Socket
    Client->>Router: WebSocket connection
    Router->>Resource: on_connect()
    Resource-->>Router: accepting result
    Router->>Socket: accept()
    loop ordered frames
        Router->>Socket: receive_media()
        Socket-->>Router: frame
        Router->>Resource: dispatch(ws, raw)
    end
    Socket-->>Router: WebSocketDisconnected
    Router->>Resource: on_disconnect(ws, close_code)
    Router-->>Client: session cleanup completed
```

Fan-out is best effort and not durable, with no replay for down or expired
nodes. Per-socket ordering depends on the transport preserving per-publisher,
per-node order, and there is no global ordering. At-least-once transports may
duplicate envelopes; the coordinator does not deduplicate them. The envelope's
`message_id` is available to applications and transport middleware but is not
added to the WebSocket payload. Publish serialization errors occur before any
transport call; transport publish failures propagate without retry. A local
send failure does not stop the listener, evict its connection or roll back the
publish. Production Redis and RabbitMQ adapters implement only
`FanoutTransport` and remain out of scope.

### 6.5. Testing Utilities

Providing first-class testing utilities keeps Falcon-Pachinko approachable for
teams who rely on tight feedback loops. The design includes two complementary
helpers—`WebSocketTestClient` and `WebSocketSimulator`—plus a pytest fixture
that encapsulates common setup. Together they support both end-to-end exercises
against a running ASGI server and hermetic unit tests that spy on the framework
internals.

The live server harness owns an ephemeral listener, waits for explicit server
readiness, tracks client sessions, and reports unacknowledged server failures
during teardown. Its default Uvicorn adapter is replaceable through the
server-adapter protocol.

```mermaid
sequenceDiagram
    accTitle: Live WebSocket server harness lifecycle
    accDescr {
        The BDD test starts the harness, which asks the server adapter to serve
        Falcon on a prebound socket. After readiness, the test connects a real
        WebSocketTestClient. During teardown the harness closes tracked client
        sessions, stops the adapter gracefully, and surfaces errors that the
        test has not acknowledged.
    }

    participant Test as BDD test
    participant Harness as LiveWebSocketServer
    participant Adapter as Uvicorn adapter
    participant Falcon as Falcon ASGI app
    participant Client as WebSocketTestClient

    Test->>Harness: start(app)
    Harness->>Adapter: start(_asgi_app(), socket)
    Adapter->>Falcon: serve with lifespan
    Adapter-->>Harness: readiness
    Harness-->>Test: base_url available
    Test->>Harness: connect(path)
    Harness->>Client: connect(path)
    Client->>Falcon: WebSocket handshake and frames
    Falcon-->>Client: responses and close
    Test->>Harness: pop_errors()
    Test->>Harness: stop server
    Harness->>Client: close tracked sessions
    Harness->>Adapter: stop()
    Adapter-->>Harness: graceful shutdown
    Harness-->>Test: surface unacknowledged errors
```

**Figure: The BDD test starts a ready live server, exchanges WebSocket frames,
then closes tracked clients and observes any unacknowledged errors during
graceful shutdown.**

#### 6.5.1. `WebSocketTestClient`

The `WebSocketTestClient` offers a lightweight façade over an existing
WebSocket client library, reducing wheel reinvention while presenting a
Falcon-flavoured API. It wraps `websockets.connect()` from the
[`websockets`](https://websockets.readthedocs.io) project because that library
already provides a reliable asyncio client with excellent RFC coverage.

- **Instantiation**:

  ```python
  WebSocketTestClient(
      app_url: str,
      *,
      headers: dict | None,
      subprotocols: list[str] | None,
      allow_insecure: bool = False,
  )
  ```

  stores the base URL and defaults, requiring opt-in for local `ws://` use.

- **Connection Context**: `async with client.connect(path)` opens a connection
  with
  `websockets.connect(f"{base}{path}", extra_headers=..., subprotocols=...)`
  and yields a `WebSocketSession` helper. Context exit guarantees closure even
  if assertions fail.

- **Session API**: The session mirrors the server-facing `WebSocketLike`
  protocol so tests read naturally:

  ```python
  async with WebSocketTestClient("wss://example.com", allow_insecure=True).connect(
      "/ws/chat"
  ) as session:
      await session.send_json({"type": "ping"})
      reply = await session.receive_json()
  ```

  JSON helpers rely on `msgspec` for encoding/decoding to maintain parity with
  runtime validation. Additional passthroughs expose `send_bytes`, `receive`,
  and `close` for full coverage.

- **Trace Collection**: Optional hooks retain a chronological log of sent and
  received values. For JSON receives, the recorded payload is the decoded
  object, not necessarily the original frame. Each `TraceEvent` has a
  monotonically increasing index, direction, payload kind and payload. Its
  default representation and `summary()` expose bounded structural metadata
  only; the retained payload remains available to trusted test and application
  code. The log integrates with pytest's assertion introspection, making it
  easy to debug sequencing issues without rendering payload values by default.

By delegating network semantics to `websockets`, the client stays thin while
still supporting TLS, custom headers, and subprotocol negotiation.

#### 6.5.2. `WebSocketSimulator`

Where the test client targets black-box integration, the `WebSocketSimulator`
acts as an injectable dependency that emulates the `WebSocketLike` contract. It
enables white-box testing of router behaviour without needing an ASGI server.

- **Construction**: `WebSocketSimulator()` accepts optional queues for inbound
  and outbound payloads plus dependency hooks. When mounted, the simulator is
  passed into a `WebSocketResource` in place of a real connection.

- **Interface**: It implements the same async methods as
  `falcon.asgi.WebSocket` (`accept`, `close`, `send_media`, `receive_media`),
  but internally uses asyncio queues so tests can inject messages or spy on
  emitted frames. `close(code)` wakes a blocked receive; queued frames are
  returned first, then receives signal peer disconnection with that code.
  Helper shortcuts (`send_json`, `pop_sent`) keep tests concise.

- **Spying and Injection**: Tests enqueue inbound messages via
  `await simulator.push_message({...})` before driving the router-owned
  session. Outbound frames are recorded in `simulator.sent_messages`, enabling
  assertions about order, payload, or metadata. Dependency injection lets tests
  exercise resources in isolation alongside fake connection or hook managers.

- **Integration with Falcon-Pachinko**: The router exposes an optional
  `simulator_factory` parameter. When supplied, `WebSocketRouter` calls this
  factory to obtain a simulator whenever a connection is created during tests.
  Production deployments omit the factory and continue using the real ASGI
  websocket instance. This pattern mirrors Falcon's existing HTTP testing hooks
  and keeps the simulator out of the hot path in production.

#### 6.5.3. Pytest Fixture

`falcon_pachinko.testing` exports a `websocket_simulator` pytest fixture that
takes no parameters and yields a `SimulatorRouterHarness`. The harness
constructs its own `falcon.asgi.App` and `WebSocketRouter`, wired with a
`simulator_factory`, and mounts the router at `/` by default. On teardown the
fixture calls `harness.discard_pending_simulator()` to drop any simulator
staged for a connection that was never established:

```python
def _websocket_simulator() -> cabc.Iterator[SimulatorRouterHarness]:
    harness = SimulatorRouterHarness()
    try:
        yield harness
    finally:
        harness.discard_pending_simulator()
```

A test registers routes on `harness.router` and then uses the async context
manager `harness.connect(path, *, initial_inbound=None)` to drive a simulated
connection through the router. `connect()` runs the router in a task, waits for
connection readiness, and yields a `SimulatorConnection` exposing `accepted`,
`closed`, `close_code`, `subprotocol`, and `sent_messages`, plus helpers such as
`pop_sent()`, `pop_sent_json()`, `push_json()`, `push_text()`, and
`push_bytes()`. Both the simulator and the underlying websocket stub are closed
automatically when the context exits:

```python
async def test_echo(websocket_simulator: SimulatorRouterHarness) -> None:
    websocket_simulator.router.add_route("/echo", EchoResource)

    async with websocket_simulator.connect(
        "/echo", initial_inbound=[({"type": "ping"}, "json")]
    ) as connection:
        assert connection.pop_sent_json() == {
            "type": "ack",
            "payload": {"type": "ping"},
        }
```

- **Lifecycle Management**: `connect()` starts `router.on_websocket()` and
  guarantees the simulator is closed and the router task awaited on exit, even
  if the resource left the socket open. Session errors propagate to the test.

- **Behavioural Testing**: Because routes can be added to `harness.router` at
  any point before `connect()` is awaited, higher-level fixtures can compose
  the harness with the connection manager or seed `initial_inbound` frames to
  exercise specific message handlers.

- **Extensibility**: Because the simulator is injectable, teams can swap in
  variants that add latency simulation, failure injection, or statistics
  gathering without altering production code.

These utilities provide a cohesive story that spans unit, integration, and
behavioural testing while keeping the production runtime free from testing
concerns.

The following class diagram summarizes how the harness composes simulators,
routers, and the original Falcon websocket stub when exercised from tests.

```mermaid
classDiagram
    class SimulatorConnection {
        +path: str
        +router: WebSocketRouter
        +simulator: WebSocketSimulator
        +request: object
        +websocket: _OriginalWebSocket
        -_json_decoder: msjson.Decoder
        +accepted: bool
        +closed: bool
        +close_code: int | None
        +sent_messages: list[object]
        +pop_sent(): object
        +pop_sent_json(payload_type): object
        +push_json(payload): None
        +push_text(message): None
        +push_bytes(payload): None
    }
    class _OriginalWebSocket {
        +accepted: bool
        +closed: bool
        +close_code: int | None
        +subprotocol: str | None
        +sent: list[object]
        +accept(subprotocol): None
        +close(code): None
        +send_media(data): None
        +receive_media(): object
    }
    class _HarnessSimulator {
        +bind_original(original): None
        +accept(subprotocol): None
        +close(code): None
    }
    _HarnessSimulator --|> WebSocketSimulator
    SimulatorConnection o-- _OriginalWebSocket
    SimulatorConnection o-- WebSocketRouter
    SimulatorConnection o-- WebSocketSimulator
    class SimulatorRouterHarness {
        +app: falcon.asgi.App
        +router: WebSocketRouter
        +mount(prefix): None
        +connect(path, initial_inbound): AsyncIterator[SimulatorConnection]
    }
    SimulatorRouterHarness o-- WebSocketRouter
    SimulatorRouterHarness o-- SimulatorConnection
    class _TestRequest {
        +path: str
        +path_template: str
        +context: SimpleNamespace
    }
    SimulatorConnection o-- _TestRequest
```

```mermaid
sequenceDiagram
    actor Developer
    participant TC as TestClient
    participant WSSim as WebSocketSimulator
    participant WSConn as WebSocketConnection
    participant App as ASGIAppUnderTest

    Developer->>TC: client.connect("/ws/chat")
    activate TC
    TC->>WSConn: new WebSocketSession()
    TC-->>Developer: session
    deactivate TC

    Developer->>WSSim: simulator.push_message(data)
    activate WSSim
    activate App
    WSSim->>App: Inject frame into router-owned session
    deactivate WSSim

    Developer->>WSConn: session.send_json(data)
    activate WSConn
    WSConn->>App: Send JSON data
    App-->>WSConn: (optional ack/response data)
    WSConn-->>Developer: (return from send)
    deactivate WSConn

    deactivate App

    Developer->>WSSim: simulator.sent_messages
    WSSim-->>Developer: Inspect recorded frames

    Developer->>WSConn: await session.close()
```

### 6.6. Automatic AsyncAPI Documentation Generation (Ambitious)

As a long-term vision, the structured nature of `WebSocketResource` and the
`on_{tag}` handlers could potentially be leveraged to automatically generate a
stub or a basic AsyncAPI document. This would further bridge the gap between
design artefacts and implementation, though it represents a significantly more
complex undertaking.

## 7. Conclusion

This report has outlined a design proposal for Falcon-Pachinko, an extension
library aimed at providing idiomatic, asynchronous WebSocket routing and
handling for the Falcon Web Framework. The proposed design introduces key
components such as the `WebSocketResource` for class-based message handling, a
flexible message dispatch system, and a `WebSocketConnectionManager` to
facilitate stateful connection management and background worker integration.

### 7.1. Summary of the Proposed Design

The core of the proposal revolves around:

- **Composable Routing**: Using a mountable `WebSocketRouter` and `add_route()`
  for both basic and advanced routing scenarios, mirroring Falcon's HTTP
  composition.

- **Flexible Dispatch**: Supporting both decorator-based (`@handles_message`,
  canonical) and convention-based (`on_{type}`, convenience) handlers for
  incoming messages.

- **Schema-Driven Development**: Leveraging `msgspec` for high-performance,
  type-safe message validation and deserialization.

- **Lifespan-Managed Workers**: Using a `WorkerController` within the standard
  ASGI lifespan for robust and predictable background task management.

- **Scalable State and Connection Management**: Providing a pluggable
  `WebSocketConnectionManager` backend and a swappable `state` proxy on
  resources to support both single-process and large-scale distributed
  deployments.

### 7.2. Benefits and Advantages

The Falcon-Pachinko extension, as designed, offers several benefits:

- **Falcon-Idiomatic Development**: It provides an interface consistent with
  Falcon's existing HTTP patterns, reducing the learning curve for Falcon
  developers.

- **Improved Organization and Maintainability**: By enabling structured message
  handling and class-based resources, it helps organize complex WebSocket logic
  more effectively than a single `on_websocket` handler.

- **Simplified Background Task Integration**: The `WorkerController` and
  lifespan integration provide a standard, robust way for background tasks to
  communicate with connected clients.

- **Adherence to Least Surprise**: The design aims to be intuitive and
  predictable for those familiar with Falcon. The design endeavours to strike a
  balance, introducing powerful new capabilities while respecting Falcon's
  characteristic minimalism and performance focus.[^1] The objective is for
  these features to feel like a natural and lean augmentation of the framework.

### 7.3. Meeting User Requirements

The proposed design directly addresses the key requirements of the initial
query:

- **Analogous Routing and Handling**: The mountable `WebSocketRouter` and
  `WebSocketResource` with its dispatch mechanisms provide a system analogous
  to Falcon's HTTP routing and responders.

- **Background Worker Mechanism**: The `WorkerController` and lifespan
  integration provide a standard, robust mechanism for background tasks.

- **Leveraging Falcon's Capabilities**: The design builds upon Falcon's ASGI
  support, `Request` object, and general architectural patterns.

- **Consistency and Least Surprise**: The API design mimics Falcon's HTTP
  counterparts where appropriate.

- **AsyncAPI as Design Artefact**: The message 'type' based dispatch aligns well
  with message definitions in an AsyncAPI document, facilitating its use as a
  design guide.

### 7.4. Final Thoughts

The Falcon-Pachinko extension has the potential to significantly enhance
Falcon's capabilities in the domain of real-time web applications. By providing
a robust yet lightweight solution for asynchronous WebSocket communication, it
can empower developers to build sophisticated interactive applications, such as
chat systems, live dashboards, and collaborative tools, with the same elegance
and performance they expect from Falcon for HTTP APIs.

The successful development and adoption of this library could broaden Falcon's
applicability, attracting developers who require first-class real-time features
within a high-performance Python framework. This, in turn, could foster a
larger and more diverse Falcon community and ecosystem, centred around both
traditional API development and emerging real-time use cases.

[^1]: <https://falcon.readthedocs.io>
[^2]: <https://asgi.readthedocs.io>
[^3]: <https://www.starlette.io>
[^4]: <https://www.starlette.io/websockets/>
[^5]: <https://channels.readthedocs.io>
[^6]: <https://channels.readthedocs.io/en/stable/topics/consumers.html>
[^7]: <https://fastapi.tiangolo.com/advanced/websockets/>
[^8]: <https://websockets.readthedocs.io>

## 8. Packaging and Distribution

The published distribution is named `falcon-pachinko` and installs the
`falcon_pachinko` import package. Setuptools discovers packages matching
`falcon_pachinko*`, excluding the internal `falcon_pachinko.behaviour` and
`falcon_pachinko.unittests` test trees. The `falcon_pachinko.testing` package
is included in the distribution because it provides public testing utilities
for consumers.

The release pipeline and its attested PyPI and GitHub Release destinations are
recorded in [ADR-002](adrs/adr-0002-attested-reconciled-release-pipeline.md).
