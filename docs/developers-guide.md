# Developer Guide

This guide captures maintainer-facing conventions that are not part of the
public user guide.

## WorkerController lifecycle

`WorkerController.start()` rejects a second start while tasks remain registered
and schedules each worker with the same keyword context. If a worker factory or
task creation fails, it closes any coroutine rejected by
`asyncio.create_task()`, cancels and awaits tasks already scheduled, and resets
the controller so the caller can retry. The original startup exception remains
primary; rollback failures or cancellation are attached to it as exception
notes. Rollback continues cleanup if the caller is cancelled. The controller
does not keep an async exit stack; the application lifespan handler owns
external resources.

`_schedule_worker()` creates the worker task and closes a rejected coroutine.
`_rollback_start()` waits for `_finish_startup_rollback()` despite caller
cancellation; that helper cancels and awaits scheduled tasks, then clears state.
`_rollback_start_preserving_error()` keeps the startup exception primary and
attaches rollback failures or cancellation as notes.

During `stop()`, the controller cancels all tasks, gathers them, and selects
the first non-cancellation exception in registration order. It then clears the
task list and re-raises that exception, if present, leaving the controller
ready to restart. The controller emits neither startup logs nor metrics and
remains telemetry-agnostic. It propagates the original startup exception to the
application startup caller, leaving application-specific logging and metrics to
the lifespan owner.

The controller does not supervise a worker that fails while running: that task
ends and `stop()` reports the exception. The reference example opts in to its
own supervision instead. Its `announcement_worker` isolates expected recipient
delivery failures, and restarts its consuming loop after unexpected failures
while logging the traceback. Failures the worker handles this way no longer
surface at `stop()`; cancellation still propagates, so `stop()` returns cleanly
on lifespan shutdown.

The worker's policy is explicit and keyword-only, forwarded by
`WorkerController.start()`:

- `send_timeout: float = 5.0` bounds each recipient send through
  `asyncio.wait_for`, so one unresponsive recipient cannot stall delivery to
  the rest.
- `restart_delay: float = 1.0` is the pause between an unexpected failure and
  the restarted loop. It is a fixed delay, not a backoff.
- `sleep: Callable[[float], Awaitable[None]] = asyncio.sleep` supplies that
  delay; tests replace it to avoid wall-clock waits.
- `observer: AnnouncementObserver = NullAnnouncementObserver()` receives spans
  and bounded counters. `examples/reference_app/observability.py` defines the
  protocol, the no-op default, and the fixed span and outcome names.
- `clock: Callable[[], float] = time.monotonic` measures
  enqueue-to-delivery durations. `AnnouncementFeed` takes the same clock and
  timestamps each publish with it; inject one clock into both so the recorded
  duration shares a time base.

`announcement_worker` is a synchronous factory: it validates the policy and
only then returns the consuming coroutine. `WorkerController.start()` therefore
raises `ValueError` for a non-positive or non-finite `send_timeout`, or a
negative or non-finite `restart_delay`, before any task exists.

Expected recipient failures — `falcon.WebSocketDisconnected` and send timeouts
— are absorbed by `_send_announcement` and logged at DEBUG with a count.
`_deliver_announcement` resolves room membership once through `connections()`
and sends to that single snapshot, so there is no second backend snapshot that
could fail inside the recipient-failure handler: a backend failure while
listing recipients propagates to the supervising loop instead of being counted
as a recipient failure. Every send is attempted before failures are classified,
and a mixed result still re-raises unexpected failures after counting the
expected ones.

Unexpected failures are logged with `logger.error(..., exc_info=...)` from the
recovery helper, preserving the traceback, and restart the loop. An
announcement dequeued at the moment of an unexpected failure is dropped, not
replayed: the reference application treats delivery as best effort and does not
buffer for retry. Observation is optional and never authoritative:
`announcement.consume` spans only the wait for the next feed event;
`announcement.deliver` covers the room snapshot and every send, so it is
emitted for every dequeued announcement, including an empty room or a snapshot
failure. `announcement.queue_to_delivery` records the duration from the
`AnnouncementFeed` enqueue timestamp to delivery completion, once per dequeued
announcement, including an empty room or a failed delivery; it excludes idle
time before publication. Delivery failures are counted per affected recipient
by the bounded outcomes `disconnected` and `timeout`, a dropped event is
counted only after a successful dequeue whose delivery was abandoned, and
restarts have their own counter. Observer methods that raise `Exception` are
isolated: a telemetry fault is logged at DEBUG and cannot change delivery or
supervision. The clock used for queue-to-delivery durations is a separate
fallible dependency, both at publication and after delivery: a clock exception
is logged at DEBUG, yields no duration, and is never counted as a delivery
failure or a dropped event. A publication whose clock fails still enqueues the
announcement, recording no enqueue time, so delivery continues without a
duration. `BaseException` subclasses, including cancellation, propagate and are
never swallowed. Spans finish without the worker's exception or traceback, and
no observation carries a workspace or connection identifier, payload, or
exception value.

Dequeue, delivery, and supervision share one coroutine. A restart therefore
reuses the injected feed, connection manager, clock, and policy without any
re-registration; splitting supervision out would duplicate the retry loop or
require a second controller, so the coupling is deliberate.

`_failure_outcomes` walks each recipient's nested `BaseExceptionGroup` leaves
and reduces them to a set of bounded outcomes, so a recipient that reports its
own group of disconnects or timeouts remains an expected delivery failure and
counts once, while an unexpected leaf in the same group is supervised.
Non-`Exception` leaves such as cancellation are re-raised.

## WebSocket session lifecycle

`WebSocketRouter.on_websocket()` negotiates the connection and runs the accepted
`WebSocketSession` inline. `on_connect()` runs after `before_connect` hooks
and before `after_connect` hooks. A falsey result rejects the connection;
`True` accepts with defaults, and `AcceptOptions` selects the subprotocol and
response headers. The router accepts after `after_connect` completes. Calling
`ws.accept()` from `on_connect()` remains a deprecated compatibility path: it
accepts immediately and changes the hook order.

Once accepted, `WebSocketSession.run()` calls `on_session_start()` and then
receives one frame at a time, awaiting `WebSocketResource.dispatch()` before it
receives the next. No task is created per frame. Setup and dispatch use the
same selected child resource, hook manager, injected services, and
connection-scoped state. Manual callers can use
`await router.negotiate(req, ws)`: rejection returns `None`, while acceptance
returns a session that has not yet run `on_session_start()`. Call
`session.run()` once to start it, or dispatch manually and call
`session.aclose()` to finish. If `run()` is active in another task, `aclose()`
waits without a timeout; cancel and await that task to bound shutdown.

The session progresses through `CONNECTING`, `ESTABLISHED`, `DISCONNECTING`, and
`CLOSED`. The cleanup promise starts only after transport acceptance
completes. If setup fails before acceptance completes, the router attempts to
close the handshake with code `1000` and does not call `on_disconnect()`. If
setup fails after resource-owned acceptance, the router still finalizes the
session.

Only native Falcon sockets use the forwarding socket adapter that preserves raw
frames and records acceptance history. Other transports are not wrapped by that
adapter; the lifecycle guard observes an exposed `unaccepted` value and records
acceptance when `accept()` completes. It does not infer acceptance from
Falcon's post-close `unaccepted` value, which is also false after a rejected
handshake. Injected simulators retain their transport implementation and
acceptance state.

The native receiver preserves raw TEXT and BINARY frames so malformed JSON can
reach `on_unhandled()` instead of failing in Falcon's media decoder. Injected
transports retain `receive_media()` compatibility; other media values are
encoded as JSON with `msgspec`, and encoding failures fail the session. The
application-wide raw-media setup provided by `router.attach()` is described in
[the responder and live-harness boundaries](#websocket-responder-and-live-harness-boundaries).

A peer disconnect retains Falcon's reported close code; a missing code uses
`1006`. `WebSocketDisconnected` raised during accepted setup or by a resource
is also a transport ending, not an application failure. An unexpected receive,
handler, or `on_session_start()` exception closes the open socket with `1011`,
then runs disconnect cleanup and propagates the original exception.
Cancellation preserves an already selected close code; otherwise it selects
`1001`, attempts to close the accepted transport, and propagates
`CancelledError`. `on_disconnect()` is attempted exactly once for accepted
sessions the router owns through cleanup, including failures in
`on_session_start()` or dispatch. A successful automatic `receive_loop=False`
handoff transfers later cleanup to the application, so the router does not call
`on_disconnect()` afterwards. `before_disconnect` hooks run first. Cleanup
changes the phase to `DISCONNECTING`, preventing later receive hooks and
handlers from starting, and runs in a shielded task without a timeout. An
interrupted hook before `on_disconnect()` may be retried during cancellation
cleanup; an interrupted `on_disconnect()` is never invoked again. Cleanup
failures do not replace a primary session failure. A normal peer-close cleanup
error propagates.

Reserved callback dispatch and its descriptor rules are documented in the
[reserved lifecycle dispatch section](#reserved-lifecycle-dispatch).

### Optional lifecycle metrics and tracing

The host can assign an application-owned `LifecycleObserver` to
`router.lifecycle_observer` before serving requests. The default is `None`;
setting it to `None` disables metrics and tracing. Router constructor calls do
not change, and no telemetry SDK, exporter, or global configuration is
installed. Each connection retains the observer selected when negotiation
starts, including its acceptance and later cleanup.

```python
from falcon_pachinko import WebSocketRouter

router = WebSocketRouter()
router.lifecycle_observer = application_observer
```

The structural adapter implements two synchronous methods:

- `record_operation(event)` receives an immutable `LifecycleObservationEvent`.
  The host increments the counter
  `falcon_pachinko.websocket.lifecycle.operations` and records
  `event.duration_seconds` in the histogram
  `falcon_pachinko.websocket.lifecycle.operation.duration`, with unit `s`.
  Durations use a monotonic clock. The remaining fields form the metric labels.
- `start_span(name)` returns a host-owned `LifecycleSpan`, or `None` when
  tracing is disabled. The framework calls `span.finish(result)` once with an
  immutable `LifecycleSpanResult`. The host finishes the span and applies the
  bounded outcome, failure category, and close-code category attributes.

Both callbacks must return promptly and avoid blocking I/O. Adapter exceptions,
including adapter-raised cancellation, are suppressed so instrumentation cannot
change WebSocket error precedence, cancellation, or cleanup. Host adapters own
SDK setup, sampling, aggregation, and export. The three span names are
`falcon_pachinko.websocket.negotiation`, `falcon_pachinko.websocket.session`,
and `falcon_pachinko.websocket.finalization`.

| Field                 | Fixed values                                                                                   |
| --------------------- | ---------------------------------------------------------------------------------------------- |
| `operation`           | `negotiation`, `acceptance`, `session_start`, `receive_termination`, `finalization`, `cleanup` |
| `outcome`             | `succeeded`, `rejected`, `failed`, `cancelled`                                                 |
| `failure_category`    | `none`, `application`, `transport`, `cleanup`, `cancelled`, `other`                            |
| `close_code_category` | `unknown`, `normal`, `going_away`, `protocol_error`, `server_error`, `abnormal`, `other`       |

The complete label space has at most `6 × 4 × 6 × 7 = 1,008` combinations per
metric instrument. It includes no connection, room, node, or message IDs; raw
paths or URLs; payloads; credentials; exception messages; or arbitrary
exception class names. Close code `1000` maps to `normal`, `1001` to
`going_away`, `1002`/`1003`/`1007`–`1010` to `protocol_error`, `1011`–`1014` to
`server_error`, and `1006`/`1015` to `abnormal`. Missing codes use `unknown`;
all remaining codes, including application codes, use `other`.

The receive measurement describes termination of the whole receive loop.
Successful frames emit no metric events or spans. Cleanup observes errors
returned as values as well as raised errors, while its exactly-once gate keeps
repeated close calls from emitting duplicate cleanup measurements.

### Lifecycle test harnesses

The simulator and live-server test harnesses are described in the
[WebSocket receive ownership section](#websocket-receive-ownership).

## Cluster fan-out maintenance

Keep `ConnectionBackend` and `WebSocketConnectionManager` as process-local
registries for live sockets. `ClusterFanout` coordinates distributed room
membership through a `FanoutTransport` that exchanges string identifiers and
floating-point lease durations as metadata, and serialized envelopes as bytes;
it never transfers live sockets. A lease is per node and room: subscribe on the
first local join, unsubscribe on the last local leave, refresh by heartbeat,
release during graceful shutdown, and let `lease_ttl` expire membership after a
crash. Resources should call `add_connection`, `join_room`, `publish` and
`remove_connection` through the coordinator, with `fanout.run` started and
stopped by `WorkerController` in the ASGI lifespan. See the
[user guide's clustered deployment section](users-guide.md#clustered-deployments),
the
[fan-out design](falcon-websocket-extension-design.md#371-cluster-membership-and-fan-out),
and the
[scalability discussion](falcon-websocket-extension-design.md#64-scalability-for-distributed-systems).

`ClusterFanout.__init__` has a method-scoped CodeScene *Excess Number of
Function Arguments* exception because its explicit, typed collaborators and
timing options form the public wiring contract; replacing them with a
configuration object or opaque keyword arguments would change that contract.
Keep this exception limited to that method, without a cohesion suppression or
project threshold change.

Delivery is best effort, with no durability or replay to down or expired nodes.
Per-socket ordering depends on the transport preserving per-publisher, per-node
order; there is no global ordering, and duplicates are possible with
at-least-once transports. The coordinator does not deduplicate; `message_id` is
available in the envelope but is not added to WebSocket payloads, so
applications needing deduplication must supply their own payload identifier.
Serialization failures occur before publication, transport publish failures
propagate without retry, and local send failures do not stop the listener,
evict connections or roll back publication. The in-memory test transport is
`InMemoryFanoutTransport`; the real two-server BDD lives in
`tests/behaviour/cluster_fanout.feature` and
`tests/behaviour/test_cluster_fanout_steps.py`.

`WorkerController` remains telemetry-agnostic. `ClusterFanout` and session
cleanup may emit standard DEBUG events with fixed fields `operation`, `outcome`,
`duration_seconds` measured with a monotonic clock, and `exception_type`; use
fixed operation and outcome values for publication, membership maintenance,
listener termination and disconnect cleanup. Keep successful message decoding
and local delivery silent, distinguish decode failures from delivery failures,
and emit no unconditional per-frame events. Envelope payload conversion is
observed too: when a context built by `dispatch_with_envelope` reaches
`convert_and_invoke_handler`, a caught `msgspec.ValidationError` emits one DEBUG
`Operation observation` record whose `operation` is `dispatch` and `outcome` is
`rejected`, carrying the bounded `expected_type` label and `exception_type`.
Schema mode does not emit that record: `dispatch_with_schema` sets
`target_type`, and its own `Schema dispatch observation` already reports
`rejected_fields` or `conversion_failed` for the same rejection. Schema decode
failures that reach `on_unhandled` before conversion likewise emit only the
schema observation. Accepted payloads, including optional payloads, emit
nothing. Exclude identifiers, payloads, exception values and tracebacks. Host
logging handlers may aggregate metrics or start and end spans using task or
context; broker decorators may measure queue waits and operations, while
existing lifecycle hooks support resource instrumentation. Filter, sample or
aggregate to bound event volume because publication and lease renewal are
frequent and DEBUG is off by default. Metrics must use fixed operation and
outcome dimensions, never room, message, connection or node IDs as labels. Keep
instrumentation optional and host-configured, with no mandatory SDK, public
resource or router constructor changes, or `WorkerController` changes.

Schema dispatch follows the same rule: it emits the bounded DEBUG record
described above rather than calling a metric client. A host that wants a
counter increments one per `Schema dispatch observation`, using `operation`
(fixed to `schema_dispatch`) and `outcome` as the only dimensions. Never add
the resource type, a tag, a payload value or an exception string as a label.
`falcon_pachinko.SchemaDispatchCounter` is a ready-made `logging.Handler` for
that: attach it to the `falcon_pachinko.dispatcher` logger, read `counts()`,
and export `rejection_ratio()`, which returns `0.0` for an empty counter. It
counts only the fixed labels in `SCHEMA_DISPATCH_OUTCOMES`, so a stray record
cannot grow the label set. Counts are unsampled: they cover exactly the records
the handler receives, so treat them as a lower bound when DEBUG logging for
that logger is sampled or filtered.

Aggregate by `outcome` and alert on a rising rate of `rejected_fields`,
`conversion_failed` or `configuration_error`: the first two mean clients
disagree with the schema, and the last means a resource is misconfigured.
`malformed` and `unknown_tag` track hostile or outdated peers.
`rejection_ratio()` divides every non-`delivered` outcome by all counted
outcomes, so alert on that ratio rather than an absolute rejection count. A
handler that raises is not a dispatch outcome: the frame was delivered, and the
exception belongs to the session driver.

Dispatch rejection timing uses `HandlerInvocationContext.monotonic_clock`,
typed as `collections.abc.Callable[[], float]` and defaulting to
`time.monotonic`. `convert_and_invoke_handler` reads it around typed-payload
conversion so the rejection observation reports a non-negative duration.
Dispatcher-created contexts use the default. Tests that construct
`HandlerInvocationContext` directly can inject controlled readings to verify
exact and clamped durations without patching the dispatcher module clock.

## Dependency bounds

The package supports Falcon releases from 4.0 up to, but not including, 4.5, as
declared by `falcon>=4,<4.5`. Falcon 4.5 remains excluded until compatibility
is verified: `falcon_pachinko/_session_socket.py` uses Falcon's private
`_receive()` method because there is no public raw receiver. Falcon follows
[semantic versioning](https://falcon.readthedocs.io/en/stable/community/releases.html#semantic-versioning),
so an incompatible API change can arrive with a new major release. This bound
keeps unverified releases outside the supported range.

The lower bound was checked on 2026-10-08 UTC (2026-10-09 in Europe/Berlin) by
installing Falcon 4.0.0 with `uv pip install falcon==4.0.0` and running
`uv run --no-sync pytest -v`: 770 tests passed and 2 were skipped. Run
`make build` afterwards to restore the normal environment. `uv.lock` is
committed and `.gitignore` does not exclude it. The dependency bounds above are
deliberately wide, so the lockfile pins the Falcon release tested by
`lint-test` and the shared coverage action; Dependabot keeps that release
current. See the [lock-file policy](#lock-file-policy) below for how the
lockfile is maintained.

The `falcon-minimum` job in `.github/workflows/ci.yml` checks the lower bound
on every pull request and every push to `main`. After `make build` installs and
validates the locked environment, the job overrides Falcon with
`FALCON_MINIMUM_VERSION`, verifies the installed version, and runs the full
suite with `uv run --locked --no-sync pytest -v`. uv's
[`--no-sync` option](https://docs.astral.sh/uv/reference/cli/#uv-run) implies
frozen mode, so this command skips environment synchronization and does not
check lock freshness. The preceding `make build` runs
`uv sync --group dev --locked` and fails on a stale lock before applying the
Falcon override. Avoiding a later sync preserves that override; `make test`
would run its `build` prerequisite and restore the locked release.

When the lower bound changes, update the `falcon` bound in `pyproject.toml`,
`FALCON_MINIMUM_VERSION` in the workflow, and `EXPECTED_FALCON_VERSION` in
`tests/workflow_contracts/falcon_minimum_fixtures.py` together. Review
`tests/workflow_contracts/test_falcon_minimum_lane.py` as well; its workflow
contract keeps those values aligned.

## Lock-file policy

This repository commits `uv.lock` to pin one reviewed dependency release set
for development and CI, despite the wide runtime bounds declared in
`pyproject.toml`. This decision supersedes the floating-resolution behaviour
recorded in issue [#83](https://github.com/leynos/falcon-pachinko/issues/83).
The [decision record](adrs/adr-0003-commit-uv-lock-for-development-and-ci.md)
explains the rationale and compatibility trade-off. The lockfile resolves the
runtime dependencies, development group and `examples` and `testing` extras
across the declared `requires-python` range.

Routine CI validates the reviewed lockfile release set, rather than every
Falcon release allowed by `>=4,<5`. Grouped Dependabot updates provide the
reviewed path for newer releases; their pull requests run locked CI. Published
distributions still expose the declared ranges to consumers.

Use `make build` to install the development environment. Its equivalent direct
command is:

```sh
uv sync --group dev --locked
```

Each locked sync is exact: it removes extras not named in that command. When an
environment needs only one optional extra, sync it with the development group
and the lockfile:

```sh
uv sync --group dev --extra examples --locked
uv sync --group dev --extra testing --locked
```

These are alternatives, not cumulative installs. When both extras are needed,
request them together:

```sh
uv sync --group dev --extra examples --extra testing --locked
```

`--locked` requires the lockfile to match `pyproject.toml`; a stale or missing
lockfile makes the command fail rather than silently resolving a different
release set. Repository-owned CI project-environment commands use `--locked`
and never regenerate the lock. Commands that sync the project environment fail
when the lock is stale. The `falcon-minimum` lane's `uv run --no-sync` commands
are frozen and do not re-check lock freshness; they run only after `make build`
has checked and synced the locked environment, then preserve the deliberate
Falcon override. The main coverage lane runs `uv lock --check` before its
pinned shared coverage action, whose project sync is maintained outside this
repository. The separate scheduled/manual mutation workflow also delegates to a
pinned shared workflow; that workflow runs `uv run --with` without `--locked`,
so uv automatically updates an out-of-date lock while preparing that job's
project environment. This mutation workflow is not a pull-request check.
`make test` runs the complete suite and requests the `examples` extra in its
locked `uv run` command. After the CI lane runs the dedicated `lint_toolchain`
step, it uses `make test-ci` to avoid running those integration tests twice
while keeping them in the local suite.

Both targets run under `pytest-xdist` with `PYTEST_WORKERS` workers (default
`2`, the billed vCPU count of the CI runner) and `--dist loadfile`, which keeps
each module's fixtures on one worker. Measured on the same two cores the suite
took 75 s serial and 41 s at `-n 2 --dist loadfile` (`load` 50 s; four workers
gained nothing). Set `PYTEST_WORKERS=0` to run serially.

### Refreshing the lockfile

- After changing dependency declarations in `pyproject.toml`, run `uv lock`,
  review the resulting changes, and commit the regenerated lockfile in the same
  change.
- For a targeted upgrade, use `uv lock --upgrade-package <name>` and review
  the lockfile diff.
- Do not run the broad `uv lock --upgrade` without reviewing the full set of
  package changes; it can update every compatible dependency.
- Bump the `ruff` and `ty` pins in the Makefile and in `ci.yml` together, not
  through the lockfile: they run as `uv tool run --from <tool>==<pin>` outside
  the project environment, and `tests/test_toolchain_versions.py` holds the two
  sites to one another.

### Scope and build environments

This lockfile governs only the development and CI project environments.
Published wheels and source distributions retain the dependency ranges from
`pyproject.toml`; consumers resolve those ranges for their own environments.
The release build runs `make release-wheel`, which uses `uv build` and the
isolated backend declared in `[build-system]`; that backend is outside the
project lock. Issue
[#209](https://github.com/leynos/falcon-pachinko/issues/209) covers runtime,
development and extra dependencies, and does not cover isolated build
requirements. Those are pinned exactly in `pyproject.toml` and hash-bound in
`build-constraints.txt`; see the release workflow guide's
[build requirements and credentials](release-workflow.md#build-requirements-and-credentials).

`make update-build-constraints` regenerates `build-constraints.txt` from the
exact pins in `[build-system].requires`; run it when a backend pin changes and
commit the regenerated file with the pin update. `make test-release-security`
runs the contracts that keep the build hash-bound and the build job free of
publication authority.

`RELEASE_BUILD_HASH_TEST=1` enables the opt-in real-build hash-enforcement test
in `tests/test_release_build_hash_enforcement.py`. CI runs it, and the release
workflow guide documents what it proves. The release helpers' public surface is
`main`, `build_release`, `BuildRecipe` and `BuildAdapters` in
`scripts/release_wheel.py`, and `verify` and `main` in
`scripts/verify_build_distributions.py`; the release workflow guide describes
the recipe and the handoff checks those functions implement.

`staged_needing_provenance(state, staged)` returns the sorted filenames of
staged distributions whose bytes differ from this run's build. It excludes
`*.sigstore.json` bundles and does not validate records; errors from listing or
hashing propagate to the caller.
`require_staged_provenance(state, staged, provenance)` calls it and raises
`ReleaseAssetError` when a listed file lacks a matching verified record in
`provenance`. `python3 -m scripts.release_assets_cli` provides the
`needs-provenance` and `require-provenance` subcommands. Both take `--publish`
and `--output`; `require-provenance` also takes `--provenance`. The
`publish-release` job runs them before `gh release upload`; see the release
workflow guide's [release jobs](release-workflow.md#release-jobs).

Tool environments are separate as well. `uv tool run` and `uv run --no-project`
do not use the project lock. A future `uvx cibuildwheel` invocation would have
its own tool environment; the current release workflow does not use it. Pins
for tools invoked by Makefile and CI remain at those call sites. This policy
adds no pins for `mbake` or `cibuildwheel`; the build backend is pinned
separately, as described above.

### Command contracts

`tests/test_uv_command_contracts.py` enforces this policy in Makefile recipes,
GitHub Actions `run:` steps and composite-action `action.yml` files, using
`tests/_uv_command_scanner.py`. The scanner reports unlocked project commands
with source lines and fails closed on unsupported shell syntax or uv and env
options that could hide a command. When adding a supported option, update the
scanner's option tables and the focused command-contract tests together.

### Dependabot

Dependabot's root `uv` entry in `.github/dependabot.yml` is the only automated
lockfile refresh path. It groups minor and patch updates into pull requests; CI
validates each candidate against the committed lock with `--locked`.
`tests/test_uv_toolchain.py` holds the updater configuration and the lockfile
contract in place.

The auto-merge workflow needs no change for this: `dependabot-automerge.yml`
keys on the actor `dependabot[bot]`, not on the ecosystem that opened the pull
request.

## WebSocket lifecycle acceptance tests

When acceptance, session-start, receive, or cleanup behaviour changes, add a
pytest-bdd scenario to `tests/behaviour/live_lifecycle.feature`. The shared
fixture in `tests/behaviour/conftest.py` starts the application from
`_live_lifecycle_server.py` under Uvicorn on an ephemeral loopback port and
connects with `WebSocketTestClient`. These scenarios exercise Falcon's real
ASGI responder over a network socket. Simulator tests remain useful for fast
resource and routing coverage, but they do not replace the live responder
contract.

Run these scenarios with `make test`; the same target runs the complete unit
and behaviour suites.

## WebSocket responder and live-harness boundaries

`WebSocketRouter.attach(app, prefix)` is the Falcon composition boundary. It
compiles the router's relative paths, registers the exact mount and descendant
catch-all routes, and installs raw-frame media handlers on the app. For a
router already mounted with `router.mount(prefix)`, call `router.attach(app)`.
The session lifecycle and disconnect behaviour are described in
[WebSocket session lifecycle](#websocket-session-lifecycle).

`install_raw_websocket_media_handlers()` wraps the app-wide TEXT and BINARY
handlers once. Inbound deserialization passes frames through as raw `str` or
`bytes` for resource dispatch; outbound serializers remain the configured
Falcon serializers. Attaching warns when it finds customized inbound handlers,
because their deserializers are replaced for every WebSocket responder on that
app. `configure_raw_frame_media(app)` provides the same idempotent setup for
manually mounted routers and other Falcon WebSocket routes. Either entry point
warns when customized inbound handlers will be replaced. Repeated installation
does not wrap a handler again.

The `ServerAdapter` protocol isolates the ASGI server. Its `task` property is
the serve-loop task, `start(app, sock)` returns only after lifespan startup and
listener readiness, and `stop()` requests graceful shutdown. The harness binds
the ephemeral socket before passing it to the adapter, then joins the task
during teardown. The default Uvicorn adapter is imported lazily and implements
that contract using Uvicorn's lifespan and graceful-stop support.

`live_websocket_server` provides a per-test runner with a fresh event loop. Its
`run()` method executes awaitables on that loop; `start()` tracks each harness
and `close()` exits servers in reverse order, cancels leftover tasks, shuts
down async generators and the default executor, and closes the loop. Startup
timeouts or failures trigger partial-startup cleanup and are reported as
`LiveServerStartupError`. A shutdown deadline records
`LiveServerShutdownError`. Unacknowledged captured application or server-task
failures are grouped into `LiveServerError` at teardown; `server.pop_errors()`
acknowledges failures a scenario has asserted. The capture handler is installed
during startup, so a custom Falcon `Exception` handler must be registered
afterwards and call `server.record_error(ex)`.

## Validation error import boundary

Use `from falcon_pachinko.utils import ValidationError` as the stable import
path for validation exceptions. New package code must raise through
`falcon_pachinko.utils.ValidationError`, keeping raise sites behind the
package's stable path. It is the same class as `msgspec.ValidationError`,
preserving existing exception handlers. The dispatcher routes validation
failures to `on_unhandled`; a `ValidationError` raised inside a handler still
propagates.

The typed alias is a direct assignment to preserve the original class object.
Ruff bans `from msgspec import ...`; PEP 695 syntax would not preserve class
identity. The line-local Pylint `prefer-type-statement` and Ruff
`non-pep695-type-alias` suppressions document those constraints.

A malformed `schema` declared on a `WebSocketResource` subclass is a different
kind of failure, and raises `TypeError` at class creation through
`validate_schema_types`. That check runs from `__init_subclass__`, so it only
sees a schema present at class creation. A `schema` assigned afterwards
bypasses it: `msgspec` reports a union mixing integer and string tags when it
first derives that union at decode time, and that configuration `TypeError`
propagates instead of becoming an `on_unhandled` fallback. Reject the
temptation to catch it at the decode site: widening the handler would leave the
invalid schema in place and disguise a schema bug as a malformed message.

## Schema-mode dispatch

Schema dispatch resolves the target before conversion. The dispatcher decodes
the frame generically with the inspection decoder described below, resolves the
schema member from the tag, validates the retained mapping when the handler is
strict, and then decodes the original frame into the resolved member with
`msgspec.json.decode`, passing the handler's strictness. Decoding straight into
the union would discard undeclared fields before the strict decision, but
keeping the generic mapping as the conversion input would lose wire-level
detail: integer mapping keys would arrive as strings, `msgspec.Raw` fields as
decoded JSON, and neither the member's declared field types nor the handler's
strictness would be applied. Inspection floats do decode as `Decimal`, so their
values stay exact, but the mapping is still not the declared payload. Do not
fall back to converting that mapping when a lenient wire decode rejects a
value: one field needing lax coercion would then change how its neighbours
decode. The shared `validate_strict_payload` path compares top-level keys with
the target's encoded field names and tag field; the check is shallow, so nested
Structs keep their own `forbid_unknown_fields` semantics. `strict=False` skips
that check and uses lax coercion in both dispatch modes. A `ValidationError`
from validation or conversion routes to `on_unhandled`; a configuration
`TypeError` (such as a mixed-tag union, an untagged Struct, or an `array_like`
member) must propagate and must not reach `on_unhandled`. See
[ADR 0004](adrs/adr-0004-schema-mode-strict-validation.md).

The inspection decode uses a `msgspec.json.Decoder` whose `float_hook` builds a
`decimal.Decimal`, not `msgspec.json.decode`. The inspection mapping is never
converted, but a default decoder would still reject a literal such as `1e400`
as out of float range before the typed wire decode could hand it to a `Decimal`
field or capture it inside `msgspec.Raw` JSON. Keep the hook on the inspection
decoder only: the wire decode must use the member's declared types, and its
`strict` value comes from the handler.

`HandlerInvocationContext.target_type` is the resolved schema member. Schema
dispatch sets it whenever a member is selected, so a conventional `on_<tag>`
handler with no payload annotation still receives the Struct rather than the
inspection mapping. It defaults to `None`; conversion falls back to the
handler's annotated `payload_type` when it is unset. Envelope dispatch leaves
it as `None`.

`SchemaDispatch` and the cached `schema_dispatch()` resolver expose the schema
member table. `resolve()` performs an exact-type tag lookup: a missing,
boolean, wrong-kind, or unhashable tag returns `None` rather than raising or
selecting a member. `schema_dispatch()` validates the schema before building
the table and raises `TypeError` for a configuration error; the table itself is
frozen and its member mapping is read-only.

Schema dispatch emits one bounded DEBUG record per dispatched frame on the
`falcon_pachinko.dispatcher` logger when DEBUG for that logger is enabled and
unfiltered, with the message `Schema dispatch observation`. Its `extra` fields
are `operation` (`schema_dispatch`), `outcome` (one of `delivered`, `malformed`,
`unknown_tag`, `no_handler`, `rejected_fields`, `conversion_failed`,
`configuration_error`), `resource_type` (the resource class name),
`handler_mode` (`registered` or `conventional`, once a handler is selected), and
`strict` (the selected handler's strictness, once known). The record never
includes the raw frame, payload values, field values, or peer-supplied tag
text. An unexpected `outcome` value is coerced to `other` rather than recorded
verbatim.

The observation records the payload decision and is emitted before the frame is
delivered. A handler that is cancelled or raises, and an `on_unhandled`
fallback that raises, therefore keep the outcome the decision reached:
`delivered` for a handler that failed after receiving its payload, and
`rejected_fields` or `conversion_failed` for a fallback that could not
complete. Delivery failures are not dispatch outcomes; they propagate to the
session driver, which decides whether to close the session. Operators can alert
on an unexpected share of `rejected_fields` or `no_handler` outcomes without
collecting message content.

## Safe diagnostics

`convert_and_invoke_handler` converts every typed envelope payload, including
`None` from omission or JSON `null`. Validation failures reach `on_unhandled`;
handler defaults are not applied.

Framework diagnostics must not call `repr()` or `str()` on raw payloads,
decoded caller values, or other caller-controlled objects. Use the shared
bounded metadata helpers in `falcon_pachinko.diagnostics` for identifiers,
types, frame kind and length, and safe scalar fields. Payload values stay
available to runtime code; their default representations, errors, logs and
trace summaries omit them.

When translating a vendor decode failure, capture only its exception class in
the `except` suite and raise the framework error after leaving that suite.
`raise ... from None` suppresses traceback display of the preceding exception,
but it does not remove the implicit `__context__` reference. Raising afterwards
avoids retaining the vendor exception and its message in either chain
attribute. Preserve application exceptions when they are propagated; diagnostic
display suppression does not sanitize an exception object retained or logged by
application code.

Application hooks and handlers that read `HookContext.raw`, fallback raw
arguments, or `TraceEvent.payload` cross a trusted boundary. Do not use payload
`repr()` or `str()` for diagnostics there; UTF-8 decoding changes
representation but does not remove secrets.

## Spelling policy

Run the spelling gate with:

```bash
make spelling
```

`TYPOS_CONFIG_BUILDER_VERSION` in the `Makefile` pins the
`typos-config-builder` release the gate runs (currently `v0.1.3`). Raise it
together with the regenerated `typos.toml`, never on its own.

The tracked `typos.toml` is regenerated on every run from the live shared
dictionary and the repository-specific `typos.local.toml` overlay. Never edit
generated entries by hand; add only narrow repository terminology to the
overlay. Because the dictionary is live, `typos.toml` must never be drift
checked in continuous integration (CI).

The shared `typos-config-builder` CLI refreshes the estate dictionary into an
untracked local cache only when the authoritative copy is newer. A valid cache
remains usable when the network is unavailable. Quoted APIs and identifiers
retain their upstream spelling; put them in backticks or fenced code blocks
where practical rather than adding broad word-level exceptions.

## Router Request Boundary

`WebSocketRouter` installs a private Falcon responder adapter with
`router.attach(app)` after `router.mount(prefix)`. Falcon routes the mounted
prefix and nested paths to that adapter; resource dispatch still needs only a
small request surface:

- `path`: the concrete request path used for route matching.
- `path_template`: Falcon's optional selected route template, read first to
  verify that the request belongs to the mounted router prefix.
- `uri_template`: the fallback when `path_template` is absent or empty.

The private `_RequestLike` protocol in `falcon_pachinko/router.py` models only
`path`. The router probes `path_template` and `uri_template` structurally so
request doubles that expose only the concrete path remain type-checkable.
Internal routing helpers should accept `_RequestLike` instead of broad `object`
parameters. This keeps request-shaped test doubles type-checkable while
documenting the attributes the router actually consumes.

A valid terminal Falcon `{name:path}` converter is normalized to its mount
prefix. Its field name may vary. Test doubles should expose `path`; include
`path_template` or `uri_template` when exercising Falcon mount validation and
the template fallback.

Keep casts to `falcon.Request` at the edge where the router calls APIs whose
public contract is Falcon-specific, such as hook notification and
`WebSocketResource.on_connect()`. Do not widen the whole router pipeline back to
`falcon.Request` unless those internals start depending on Falcon-only
attributes.

### URI-template compiler boundary

`falcon_pachinko/_uri_template.py` is the private shared compiler for full-path
and prefix matchers. The router uses both forms for top-level routes, while
nested subroutes use the prefix form. The compiler escapes every literal run
before building the regular expression, and validates placeholder braces,
unique Python-identifier names, and parameter layouts first. Placeholders
capture non-empty path segments; a segment may contain one placeholder or a
terminal adjacent pair, while other multi-placeholder layouts are ambiguous.
Compilation happens before router registration state is mutated, so invalid
templates fail at registration or mount time with `ValueError` rather than
being deferred to connection dispatch.

### `_RouteMatch` and `_Dispatch`

`_RouteMatch` holds what the prefix match produced: `params: dict[str, str]` and
`remaining: str`, the path segment still to be consumed. As
`_resolve_subroutes` walks a resource's nested subroutes, it updates the same
`_RouteMatch` in place, consuming `remaining` and merging each subroute's
captured parameters into `params`.

`_Dispatch` is a mutable, per-connection-attempt bundle of `route`, `req`,
`ws`, and `match`. It is built once in `_negotiate_route` and threaded through
`_execute_route_with_error_handling`, resource and subroute resolution, hook
notification (`_prepare_connection_context` fires `before_connect`;
`_finalize_connection`, and `_execute_resource_handler` on error, fire
`after_connect`), the resource's `on_connect` handler
(`_execute_resource_handler`), and finalization (`_finalize_connection`).
Bundling these fields means a step that changes route state — subroute
resolution, or a hook that rewrites `params` — is visible to every later step,
rather than requiring `route`, `req`, `ws`, `params`, and `remaining` to be
threaded positionally through each helper.

`req` is cast to `falcon.Request` at the point `_Dispatch` is constructed in
`_negotiate_route`, consistent with the cast-at-the-edge policy described above.

## Live WebSocket acceptance tests

Use the public `LiveWebSocketServer` harness from `falcon_pachinko.testing`
when a test must exercise Falcon's real responder lifecycle, including
acceptance, middleware, message reception, and shutdown. It runs Uvicorn on an
ephemeral loopback port with ASGI lifespan enabled. The `live_websocket_server`
fixture provides loop-bound helpers for synchronous tests;
`WebSocketTestClient` can also be managed directly with an `AsyncExitStack`. The
`testing` extra and `dev` dependency group include `uvicorn>=0.34,<1` for this
harness and the live routing tests. The test server imports Uvicorn lazily and
uses its lifespan readiness and graceful-shutdown APIs; the behavioural
contract belongs to Falcon-Pachinko's adapter protocol, not to Uvicorn.

Run the reference application's live pytest-bdd scenarios with:

```bash
uv run pytest -q tests/behaviour/test_reference_example_live_steps.py
```

The feature covers the nested authenticated reference route, schema-decoded
message dispatch, worker broadcast, connection cleanup, and a rejected
handshake. Simulator tests remain useful supplementary coverage for isolated
resource and routing behaviour. They do not prove Falcon's actual ASGI
responder or lifespan behaviour.

Test request doubles must expose `path`. When template lookup matters, provide
`path_template` or `uri_template`: the router reads `path_template` first,
falls back to `uri_template` when it is absent or empty, then uses an empty
template for root-mounted routing. Add one of these optional fields when
testing Falcon mount validation.

## Reserved lifecycle dispatch

The `on_connect`, `on_session_start`, `on_disconnect` and `on_unhandled`
callbacks are driven by the connection lifecycle, never by an envelope `type`,
so the dispatcher refuses to resolve them by convention.

The conventional allowlist is `_conventional_handler_names` in
`falcon_pachinko/resource.py`, computed once per class by
`_init_conventional_handler_names`. Class creation inspects each `on_*`
attribute with `inspect.getattr_static` rather than `getattr`, so a descriptor
named `on_*` cannot run, or raise, while the class is being created; the raw
attribute it returns means only a plain coroutine function is admitted. A
`@staticmethod` is not: it has no `self` for the dispatcher to pass. A
`@classmethod` is not either: it would receive the class in that position.
`functools.partialmethod` is excluded explicitly, because from Python 3.13
`inspect.iscoroutinefunction` unwraps it, so the raw descriptor would be
admitted on some interpreters and not others, and because class access yields a
generated wrapper rather than the function the test saw. The predicate still
unwraps it for the reserved-name check, so a callback cannot hide behind one.

`LIFECYCLE_CALLBACK_NAMES` and `is_lifecycle_callback`, both in
`falcon_pachinko/handlers.py`, are the single source of truth: registration
(`WebSocketResource.add_handler`, `@handles_message`) calls the predicate
directly, and the conventional allowlist that
`dispatcher.find_conventional_handler` consults is built from it, so the two
paths cannot drift. `is_lifecycle_callback` unwraps both sides of every
comparison with `_unwrap_handler`, then checks the callable's own `__name__`
and, failing that, identity against the reserved entries in the owner's MRO,
which is what catches a neutral alias such as `on_bye = on_disconnect` or a
function copied from a parent resource under a new name.

`_unwrap_handler` peels `functools.partial`, a `_HandlesMessageDescriptor` (the
object `@handles_message` returns), the standard-library descriptor families
(`functools.partialmethod`, `functools.singledispatchmethod`,
`functools.cached_property`, `property`), `classmethod` and `staticmethod`
objects, and bound methods. For the generated class-view of a `partialmethod` or
`singledispatchmethod`, `_descriptor_view_owner` follows the descriptor
backlink the view carries. A `functools.wraps` wrapper is deliberately *not*
unwrapped: it is a distinct function that only borrows metadata, so following
`__wrapped__` would over-reject an unrelated handler.

Explicit registration takes precedence: dispatch looks up the exact envelope
`type` first and falls back to convention only on a miss, so a reserved tag
stays legal for a distinct method; see §3.6 of the
[design document](falcon-websocket-extension-design.md).

## WebSocket receive ownership

After route resolution and connection hooks, `WebSocketRouter` calls
`on_connect()` and `after_connect`, then accepts the connection. By default,
the router runs the accepted session inline. Set `receive_loop=False` to run
`on_session_start()` and then hand later reception and cleanup to the
application. The router releases its dispatch guard at that point and does not
later run `on_disconnect()`; the application owns those operations. If startup
fails or closes the socket, the router retains ownership and applies normal
failure cleanup. In the default mode, `WebSocketSession.run()` calls
`on_session_start()` and repeatedly receives one frame, adapts decoded values
to raw JSON frames when needed, and awaits `WebSocketResource.dispatch()`
before reading the next frame. It creates no per-frame tasks. The selected
child resource, bound hook manager, injected services, and connection-scoped
state proxy are the same objects prepared for connection setup. Manual callers
can use `negotiate()` to retain the session handle and choose when to run or
close it. `negotiate()` itself returns before startup regardless of
`receive_loop`; calling `session.run()` starts router-owned processing, while
manual dispatch and `session.aclose()` leave startup and dispatch to the caller.

Falcon may decode incoming media before `receive_media()` returns it, so the
receive loop does not itself guarantee exact raw TEXT or BINARY input.
`router.attach()` enables raw input for all WebSocket routes on the app while
preserving the configured outgoing TEXT and BINARY serializers. For a manually
mounted router or another Falcon WebSocket route, call
`configure_raw_frame_media(app)` before Falcon constructs WebSockets. Both
entry points use the same idempotent setup and warn when customized inbound
handlers will be replaced; Falcon's default decoding applies when neither is
used.

An ordinary peer disconnect runs `before_disconnect` hooks and then attempts
`on_disconnect(ws, peer_code)` once; a missing peer close code maps to 1006.
Cancellation preserves a close code already selected by the handler, server, or
transport. Otherwise the router selects 1001 and attempts a best-effort close
while the accepted transport remains open. The shielded cleanup continues
through both cleanup stages and attempts `on_disconnect()` exactly once.
Unexpected receive or handler exceptions close with 1011, run best-effort
disconnect cleanup, and re-raise the original exception. Failure in
`after_connect` or `accept` before acceptance completes attempts a code-1000
handshake close and does not call `on_disconnect()`. An ordinary exception from
`on_session_start` happens after acceptance, closes with 1011, and passes 1011
to cleanup even though the receive loop has not started. Cancellation during
`on_session_start` uses 1001 unless a close code was already selected, attempts
to close the accepted transport, and propagates. A normal peer-cleanup
lifecycle error propagates. During accepted-session failure cleanup, errors are
logged by exception type and do not replace the session failure.

Test sockets must terminate receive loops. `DummyWS` and `RecordingWS` return
their scripted frames in order and then signal peer disconnection. The
simulator drains queued frames before reporting closure; `close(code)` wakes a
pending receive. `SimulatorRouterHarness.connect()` starts
`router.on_websocket()` as a task, waits for accept/close/readiness, and on
exit closes the simulator and awaits the router task. Unit and simulator tests
use this harness for fast lifecycle coverage.

The public `LiveWebSocketServer` harness and `live_websocket_server` fixture
run real Falcon ASGI apps under Uvicorn on ephemeral loopback ports. The
two-node fan-out scenario uses a dedicated event loop and an `AsyncExitStack`
for both servers, their workers, and real `WebSocketTestClient` sessions. Its
stack closes sessions before workers and servers, then closes the loop. The
real router-session scenarios prove frame order, binary handling, fallback
continuation, replies, failure close codes, and peer disconnect callbacks over
network sockets. Run those scenarios with `make test`; run the documentation
gates with `make markdownlint` and `make spelling`.

## Lint and Typecheck Toolchain

`make lint` provisions nose, then runs `make interrogate` (`--fail-under 100`
over `falcon_pachinko`, `examples`, `scripts`, `tests` and `tools`, so every
module, class and function needs a docstring), Ruff, both Pylint passes,
ambrleaks and the blocking nose duplication gate. The `interrogate` target also
fails on any `MISSED` row, because interrogate rounds its percentage to one
decimal and so passes a lone gap in a repository this size. The one
`@typ.overload`ed method, `notify_before_disconnect`, is ignored by name in
`[tool.interrogate]` because interrogate does not recognize the `typ` alias and
Ruff (D418) forbids a docstring on a stub; because that name also hides the
implementation, `tests/workflow_contracts/test_interrogate_gate.py` asserts
that the exclusion names only that method and that the implementation has a
docstring. The same test holds the pin, the flags, the targets, CI's uv setup
and the failing paths of the target. `make typecheck` runs
`ty check --extra-search-path .` against `falcon_pachinko`, `tests`, `tools`,
and the release helpers `scripts/release_assets.py`,
`scripts/release_assets_cli.py`, `scripts/release_version.py`,
`scripts/release_provenance.py`, `scripts/release_wheel.py` and
`scripts/verify_build_distributions.py`. These are the complete local and CI
checks; they need no wrapper or second manual step.

Ruff is pinned at 0.16.4 via `RUFF_VERSION` in the Makefile, and the same
version is installed in `.github/workflows/ci.yml` with
`uv tool install ruff==0.16.4`. `make lint` runs `ruff check .`, covering the
repository's Python sources, scripts and tests. Ruff runs in preview mode,
targets py312, and also formats Python code blocks embedded in Markdown.

`ty` is pinned at 0.0.74 via `TY_VERSION` in the Makefile, with a matching
`uv tool install ty==0.0.74` step in CI. `ty` is pre-1.0 and its diagnostics
shift between releases, which is why the version is pinned rather than left
floating.

`tests/test_toolchain_versions.py` is a contract test asserting that the
Makefile pins and the CI pins name the same version, without hard-coding a
version itself. Bump both sites together when upgrading either tool. The same
file pins the structure of the Pylint passes described below.

### Import conventions

Import `msgspec.inspect` as `msinspect`:

```python
import msgspec as ms
import msgspec.inspect as msinspect
import msgspec.json as msjson

msinspect.type_info(int)
```

Ruff rejects member imports such as `from msgspec.inspect import type_info` with
`ICN003`; it rejects a missing or different `msgspec.inspect` alias with
`ICN001`. The `[tool.ruff.lint.flake8-import-conventions]` table in
`pyproject.toml` is the authoritative source for aliases and `banned-from`.
Change that table, not this guide, to alter enforcement. When the configured
convention changes, update this guide to match.

### Pylint passes

Pylint runs twice, in two isolated `uv tool run` environments. Neither pass
touches the project `.venv`, whose interpreter, supported Python versions, and
test matrix are unaffected.

Table 1. Pylint passes run by `make lint`.

| Target             | Interpreter                      | Configuration        | Checks                                     |
| ------------------ | -------------------------------- | -------------------- | ------------------------------------------ |
| `make lint-pylint` | PyPy 8.0.0, Python 3.12.14 build | `pyproject.toml`     | Classic, built-in Pylint messages          |
| `make lint-df12`   | CPython 3.14                     | `pylintrc-df12.toml` | df12-python-lints checkers, then ambrleaks |

The linter's interpreter and the source's Python baseline are separate
settings. Both configuration files pin `py-version = "3.12"`, so
version-sensitive checks follow the project's 3.12 baseline rather than the
host interpreter. In particular, the df12 pass runs on 3.14 without flagging the
`from __future__ import annotations` imports that baseline-3.12 modules need:
`redundant-future-annotations` (C9112) stays dormant below a 3.14 baseline.

Both passes run on every core (`--jobs=0`) and pin Pylint 4.0.8 and `astroid`
4.0.4 through `PYLINT_VERSION` and `ASTROID_VERSION`. Pylint 4.0.8 is the
newest release, and it declares `astroid>=4.0.2,<=4.1.dev0`, which excludes
`astroid` 4.3.x. The upgrade to `astroid` 4.3.1 is therefore deferred until a
Pylint release accepts it, and a test asserts that
`make lint-pylint ASTROID_VERSION=4.3.1` fails dependency resolution.

The df12 pass additionally pins `df12-python-lints` 0.4.0 through
`DF12_PYTHON_LINTS_VERSION`, installed from the commit named by
`DF12_PYTHON_LINTS_REF` (390ab091, which stops `--jobs` from repeating each
message once per worker; no release tag carries it yet). The runtime check
refuses to run if any other version of `df12-python-lints` is installed. Both
Pylint passes run with `--jobs=0`.

#### The classic pass on PyPy

PyPy 8.0.0 is the first PyPy release with a Python 3.12 build, and its
maintainers label that build beta quality. The pass establishes lint-toolchain
compatibility only; it says nothing about running the application on PyPy.

The pass needs no shim. PyPy 7.3.22 raised `TypeError` on
`types.FunctionType.__text_signature__`
([pypy/pypy#5458](https://github.com/pypy/pypy/issues/5458)), which crashed the
`astroid` bootstrap on every run; the estate's pylint-pypy-shim existed to
work around that. The bug was fixed twice: PyPy stopped raising from 7.3.23, and
`astroid` 4.3.0 learned to tolerate it. This repository relies on the PyPy
fix, so vanilla `astroid` 4.0.4 bootstraps and inspects live objects on PyPy
8.0.0. The `astroid` fix, and its related `__class_getitem__` robustness fix,
arrive with the deferred 4.3.1 upgrade. This repository never used the shim, so
the PyPy pass is an initial adoption rather than a shim removal.

uv's built-in interpreter catalogue does not yet list PyPy 3.12, so
`tools/pypy-downloads.json` names the official PyPy 8.0.0 tarballs and their
published SHA-256 sums for Linux (x86-64 and AArch64, glibc 2.28 or newer) and
macOS (Apple silicon and Intel). `make lint-pylint` passes that manifest to uv,
which refuses any download that does not match, installs the interpreter into
`.uv-python` rather than uv's shared store, and keeps it off `PATH` with
`--no-bin`. Other platforms, including Windows and musl-based Linux, fail with
uv's "No download found" error.

To use another interpreter, set `PYLINT_PYTHON` to its path. Before Pylint runs,
`tools/check_lint_runtime.py` inspects the interpreter inside the tool
environment and rejects anything other than PyPy 8.0.0 on Python 3.12 with the
pinned Pylint and `astroid`, whether or not the variable was overridden. The
df12 pass runs the same check for CPython 3.14.

#### Failed analysis fails the gate

Both configuration files enable `syntax-error` and the fatal diagnostics
(`fatal`, `astroid-error`, `parse-error`, `config-parse-error`, and
`method-check-failed`) by name. Pylint reports these even under
`disable = ["all"]`, but an explicit disable of any of them lets an unparsable
or unanalysable module pass with exit status 0. The contract tests reject any
configuration or Makefile command that disables them.

#### Plugin isolation and pragma validation

Only `pylintrc-df12.toml` loads `df12_python_lints`, so the PyPy pass cannot
inherit the plugin through shared configuration, and its tool environment does
not contain the plugin at all. Inline pragmas such as
`# pylint: disable=trivial-attribute-wrapper` name df12 messages that the
classic pass never registers, so that pass disables `unknown-option-value`
(W0012). The df12 pass registers both the core and the df12 messages and
enables W0012, so every pragma name is still checked for typos exactly once.

#### State and caches

Each pass keeps its persisted Pylint state in its own directory under
`.cache/pylint`, named for its runtime, so neither reads the other's
statistics. CI keys `.uv-python` by runner OS and architecture plus the
Makefile and `tools/pypy-downloads.json`. It keys `.uv-cache` by runner OS and
architecture plus the Makefile, `pylintrc-df12.toml`,
`tools/pypy-downloads.json`, `pyproject.toml` and `scripts/**`.

#### Coverage and tests

`PYLINT_TARGETS` covers `falcon_pachinko` (listing its `unittests` and
`behaviour` directories explicitly, because they carry no `__init__.py`),
`tests`, `examples`, `tools`, and every top-level `scripts/*.py` module. Both
Pylint passes use this same target list, so the scripts and tests receive
classic and df12 checks. Recursive directory discovery covers nested test and
tool packages. None of these Python files needs syntax newer than Python 3.12,
so no separate CPython classic pass exists. The three inline script blocks under
`examples` declare dependencies but no Python version.

`tests/test_lint_toolchain_integration.py` (marker `lint_toolchain`) runs the
Makefile's own commands against the real interpreters. The tests provision PyPy
on their first run, so they need network access once, and they never skip. CI
runs them as a dedicated step after `make lint`.

`ambrleaks`, also from df12-python-lints, runs at the end of `make lint-df12`
and scans syrupy `.ambr` snapshots for unredacted values.

### Suppression policy

Every `noqa`, `pylint: disable`, or `type: ignore` pragma must carry a reason
in the same comment. The df12-python-lints C9106 and C9107 checkers reject bare
pragmas.

### Nose code duplication gate

`make lint` provisions and runs a blocking duplication gate. The gate is the
installed `df12-duplication` command from
[df12-python-lints](https://github.com/leynos/df12-python-lints), pinned by
commit in the Makefile (`DF12_GATES_SHA`) and run in CI through the
shared-actions `df12-duplication` action; its behaviour, tests and benchmarks
live in df12-python-lints. The detector is `corca-ai/nose` v0.20.0: the
Rust-built `nose` executable, not the unrelated Python package of the same name.
`df12-duplication install` downloads only official release archives and
verifies them against the platform-specific SHA-256 digest table shipped in the
package; it does not use cargo-binstall. `[tool.nose] version` is the only
detector pin. The command validates that configured roots exist and contain
Python candidates after the explicit exclusions, and fails with status 2 if any
root has no effective Python sources. Stale allow-rule diagnostics say
“unmatched in this scan” because absence from a ranked report does not prove
that duplication has disappeared. The design was adapted from
[Episodic PR #276](https://github.com/leynos/episodic/pull/276).

The scan covers production modules under `falcon_pachinko/`. Setuptools uses
package discovery with the `falcon_pachinko*` include pattern and excludes
`falcon_pachinko.behaviour*` and `falcon_pachinko.unittests*`. The installed
distribution therefore includes `falcon_pachinko.testing`, but omits the
behaviour and unit-test support packages. These package-discovery rules are
separate from the duplication gate's source exclusions for `testing/`,
`unittests/`, and `behaviour/`. The gate also omits `examples/`, top-level
`tests/`, `tools/`, and maintenance `scripts/`: these are examples, tests, and
tooling, rather than shipped production modules. The configured roots are
passed together in one detector invocation so cross-root families remain
visible. The initial report selected only `__init__.py`, `exceptions.py`,
`router.py`, and `websocket.py`, with no excluded paths.

`make build` installs the `dev` dependency group with
`uv sync --group dev --locked`; it does not install the optional `examples`
extra. `make test` requests that extra when it runs pytest. Before running an
example program or a direct test command that needs example-only dependencies
such as `aiosqlite`, use `uv sync --group dev --extra examples --locked`. See
the [lock-file policy](#lock-file-policy) for how exact syncs select extras.

The detector runs `syntax,semantic,near`, with a minimum of 24 intermediate-
language tokens, `surface = "all"`, and `top = 0`, which asks for every family
so the report is never capped; concordat's `python-duplication-gate` rule
(NS-001) requires it. `all` widens the report surface to families nose keeps
off its dashboard. The semantic channel supplies a limited, witness-backed
check; it is not a guarantee of finding every Type-4 clone.

The gate runs as isolated tooling through `uv tool run`; the package's Python
`>=3.12` floor, platform support, and runtime dependencies remain unchanged.
The pinned official binaries cover Linux glibc and macOS on x86-64 and AArch64.
The gate uses POSIX file locking and directory operations, so native Windows
gate use is unsupported; use POSIX or WSL. Missing trusted binaries are
provisioning errors, with no source-build fallback. `NOSE_BIN` may select
another binary; relative paths resolve from the repository root.

Use these Make targets:

```text
make duplication
make duplication-allow FIRST='path[::name]' [SECOND='path[::name]'] REASON='...'
```

`make duplication` installs the detector first. The allow target reads `FIRST`,
`SECOND` (a whitespace-separated list), and `REASON` only when supplied on the
Make command line. Each TOML entry must have a non-blank reason and cover every
location in one family. Every key in a `members` entry must match at least one
location, so unused keys cannot widen an exception. Partial entries cannot be
combined to allow a family. A named key matches only the exact reported unit
name, never an unnamed fragment. The CLI accepts repeated `--second` values for
families with more than two members. Updates preserve TOML comments, are
idempotent, and use an atomic writer protected by a stable sidecar advisory
lock. That lock coordinates participating allow commands, not unrelated editors.

Review an unmatched stale entry against source or a sufficiently widened
relevant scan before removing it; do not delete it automatically. In this
ranked report, “unmatched” can mean that a family fell below the cutoff.

The repository's initial families were adjudicated as follows:

| Family                                                                                    | Decision and reason                                                                                                                                                                                                                                                                                                                                                                                                                                           | Regression evidence                                                                                                                                               |
| ----------------------------------------------------------------------------------------- | ------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | ----------------------------------------------------------------------------------------------------------------------------------------------------------------- |
| `exceptions.py::__init__` and `websocket.py::__init__`                                    | Intentional. The constructors belong to independent exception base classes and preserve different parameter and message contracts. A shared base or formatter would couple separate error domains without shared validation logic.                                                                                                                                                                                                                            | `falcon_pachinko/unittests/test_exceptions.py`                                                                                                                    |
| Import fragments in `router.py` and `__init__.py`                                         | Intentional. The router imports implementation dependencies; the package initializer re-exports the public package surface. A separate helper would add an import-only module, while routing router imports through the initializer would create a cycle. Nose gives this fragment no unit name, so exact path-only keys are necessary; a future unnamed family must include locations in both files, and every listed path must match at least one location. | `tests/test_package_exports.py`                                                                                                                                   |
| `_uri_template.py::compile_uri_template` and `_uri_template.py::_compile_prefix_template` | Retained as separate thin variants of the existing `_compile_template_with_suffix`: complete URI matching permits an optional trailing slash, while prefix matching enforces segment boundaries. The main-branch extraction changed the module path but not these contracts.                                                                                                                                                                                  | `falcon_pachinko/unittests/test_router.py::test_template_compilers_keep_complete_and_prefix_match_semantics` and `falcon_pachinko/unittests/test_uri_template.py` |
| Unnamed fragments in `diagnostics.py`                                                     | The sequence and mapping code emits different opening delimiters. Sequence traversal preserves list or tuple shape; mapping traversal filters and normalizes keys and reports omitted entries. A shared renderer would couple their distinct output and budget rules. Nose supplies no unit names, so this exact path-only key also covers future fragments in the file; review them rather than treating the entry as blanket approval.                      | `tests/test_diagnostics_unit.py`                                                                                                                                  |
| `_session.py` and `websocket.py` unnamed guard fragments                                  | Intentional. Nose reports both empty-list guards as unnamed fragments, so path-only keys are required. Session cleanup raises the first failure and annotates later failures; room broadcasting re-raises one failure or groups several. Sharing the guard would couple distinct error contracts. The exception covers only families located in both named modules; review any future matching family.                                                        | `falcon_pachinko/unittests/test_router_session.py` and `tests/test_connection_manager_unit.py`                                                                    |

The lifecycle changes retain seven additional, narrowly scoped fragment
families:

| Family                                                                  | Decision and reason                                                                                                                                                                                                                                                          | Regression evidence                                                                                                         |
| ----------------------------------------------------------------------- | ---------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------------- | --------------------------------------------------------------------------------------------------------------------------- |
| `None` guards in `_session_instrumentation.py` and `_session_socket.py` | Missing cleanup instrumentation is a no-op; an omitted close code needs no validation. A shared generic guard would obscure these separate optional-value contracts.                                                                                                         | `falcon_pachinko/unittests/test_session_instrumentation.py` and `falcon_pachinko/unittests/test_session_socket.py`          |
| Type-only imports in `_session_context.py` and `_router_lifecycle.py`   | The session context declares shared structural contracts; route lifecycle code defines its route-specific dispatch objects. Each module needs its own type namespace, and centralizing import scaffolding would add an import-only module without sharing runtime behaviour. | `falcon_pachinko/unittests/test_lifecycle_operation_model.py` and `falcon_pachinko/unittests/test_session_receive.py`       |
| Observer imports in `_observability.py` and `_session_driver.py`        | The observer boundary annotates event and span types; the session driver annotates operation and failure categories. Keeping those type-only imports beside their consumers avoids an import-only module and preserves each module's type surface.                           | `falcon_pachinko/unittests/test_session_instrumentation.py` and `falcon_pachinko/unittests/test_lifecycle_observability.py` |
| `_session_socket.py` and `lifecycle.py` adapter fragments               | The socket adapter records transport acceptance history; `LifecycleGuard` owns router phases and compatibility policy. Their state transitions have different owners and must remain at those boundaries.                                                                    | `falcon_pachinko/unittests/test_session_socket.py` and `falcon_pachinko/unittests/test_router_lifecycle.py`                 |
| `websocket.py::ConnectionBackend` and `protocols.py::WebSocketLike`     | The backend is a live-socket registry contract; `WebSocketLike` describes one transport. Similar operations do not make registry storage part of a transport protocol.                                                                                                       | `tests/test_connection_manager_unit.py` and `falcon_pachinko/unittests/test_protocol_transport_lifecycle.py`                |
| `lifecycle.py::send_text` and `lifecycle.py::send_json`                 | These public calls have distinct payload contracts and operation names; their transport fallback already lives in `_send_with_media_fallback`.                                                                                                                               | `falcon_pachinko/unittests/test_lifecycle_operation_model.py`                                                               |
| `_testing_harness.py::accept` and `_testing_harness.py::close`          | Separate protocol methods publish different readiness and close states; factoring their small wrappers would hide those method-specific contracts.                                                                                                                           | `tests/test_websocket_simulator_fixture_unit.py` and `tests/test_websocket_simulator_unit.py`                               |

No application code was changed to clear the initial report. The gate modules
and tests are focused adoption evidence, not a detector benchmark; no benchmark
result or performance claim from Episodic applies to this repository.

## Build Environment

The `build` target owns the local virtual environment. It depends on the
`.venv` target, which runs:

```sh
uv venv --clear
```

This deliberately replaces an existing `.venv` before
`uv sync --group dev --locked`. The behaviour matches CI, where a previous step
may already have created the directory. Without `--clear`, modern `uv` exits
with an error when `.venv` exists, causing downstream gates such as
`make typecheck` to fail before they reach analysis.

`uv.lock` is a prerequisite of `build` for the same reason `pyproject.toml` is
one of `.venv`: a lockfile change should visibly invalidate the environment
rather than leave the build graph claiming nothing changed.

Prefer Makefile targets over invoking tools directly. When changing the
Makefile, run `mbake validate Makefile` and the relevant commit gates before
committing.

## Mutation testing

Mutation testing asks a different question from the rest of the suite. The
tests answer "does this behaviour work"; a mutation run answers "would the
suite notice if `falcon_pachinko` were wrong". It is informational, it is slow,
and it never gates a pull request.

Run it locally with:

```sh
make mutation           # mutate the package against the whole suite
make mutation-results   # list the last run's mutants and their statuses
```

`make mutation` runs `mutmut` through `uv run --locked --with mutmut==3.6.0`,
so the tool is injected at call time and is deliberately not a project
dependency. `make mutation-results` prints one line per mutant, grouped by
status. To see what a surviving mutant actually changed, ask mutmut directly:

```sh
UV_PYTHON=3.13 uv run --locked --with mutmut==3.6.0 mutmut show <mutant-name>
```

A run leaves a generated `mutants/` tree in the working directory. It is
untracked and ignored, and pytest is configured to skip it: mutmut runs the
suite from inside that tree, so the copy holds a second file for every test
module under the same import name, and collecting both aborts the repository's
own `make test` with an `ImportPathMismatchError`. The `norecursedirs` entry in
`[tool.pytest.ini_options]` is what prevents that; deleting `mutants/` is safe
whenever its results are no longer needed.

The `[tool.mutmut]` section in `pyproject.toml` is the whole configuration:

- **`source_paths`** is `falcon_pachinko/`, so the CLI, the harness in
  `falcon_pachinko/testing/` and the rest of the package are mutated.
- **`do_not_mutate`** excludes `falcon_pachinko/unittests/` and
  `falcon_pachinko/behaviour/`. Those are the package's own tests, and a
  mutation in a test module can never be killed: mutmut pairs a mutant with the
  tests that execute it, and a test module is not executed by the suite it
  belongs to. Left in, they were 1951 of 4431 mutants, 1909 of them reported
  `no tests`, and a mutation that raised on import — `test_app_install.py` is
  loaded as a pytest plugin — stopped collection outright rather than failing a
  test.
- **`also_copy`** carries `tools/`, `examples/` and `docs/` into the `mutants/`
  tree that mutmut runs in. mutmut copies only `tests/`, `pyproject.toml`,
  `setup.cfg` and root `test*.py` by default. Two modules in `tests/` import
  the first two trees through `sys.path`; the executable quick-start test reads
  `docs/users-guide.md` relative to its copied file.
- **`pytest_add_cli_args_test_selection`** names the three test trees the run
  uses: `tests/`, `falcon_pachinko/unittests/` and `falcon_pachinko/behaviour/`.
- **`pytest_add_cli_args`** drops five test paths and one marker.
  `--ignore=tests/workflow_contracts`,
  `--ignore=tests/test_toolchain_versions.py`,
  `--ignore=tests/test_uv_toolchain.py` and
  `--ignore=tests/test_uv_command_contracts.py` are repository-tooling
  contracts that read `.github/workflows/`, `.github/actions/`, `Makefile`,
  `uv.lock`, `pylintrc-df12.toml` and `.markdownlint-cli2.jsonc` — none of
  which mutmut copies into `mutants/`, so all four fail the baseline there.
  They say nothing about `falcon_pachinko/`'s behaviour, so excluding them
  costs the mutation score nothing. `--ignore=tests/test_release_archives.py`
  excludes the distribution archive test, which builds with `uv` and installs a
  wheel in a fresh virtual environment that the `mutants/` tree cannot support.
  `-m "not lint_toolchain"` drops the tests that provision a PyPy interpreter
  and reach the network; `-p no:cacheprovider` keeps the run from writing a
  cache into the copied tree. Mutmut has no `runner` key in 3.6.0, so these
  arguments are the whole lever.

`.github/workflows/mutation.yml` runs the estate's reusable workflow
(`leynos/shared-actions/.github/workflows/mutation-mutmut.yml`) weekly and on
manual dispatch. There is no pull-request trigger: a mutation run executes the
whole suite once per mutant, which is not a per-commit cost. The caller passes
`paths: "falcon_pachinko/"`, an empty `module-prefix-strip` (the package is
top-level, not `src/`-layout) and `python-version: "3.13"` to match
`.github/cv005.toml` and `ci.yml`. The scheduled run is scoped to files changed
in the last week, so a quiet week finishes in seconds; a dispatch runs
everything. Results land in the job summary and as the `mutation-report-mutmut`
artefact.

## Coverage and CodeScene

`coverage-main.yml` owns both persistent coverage outputs: the CodeScene upload
and the ratchet baseline. `ci.yml` generates coverage on a pull request only,
for its own ratchet check, and no workflow a pull request can reach names a
CodeScene action, runs a `cs-coverage` command, calls the service's host,
carries `CS_ACCESS_TOKEN`, or forwards every secret with `secrets: inherit`.
That separation is the estate rule CV-005.

It is not tidiness. Between 2026-09-16 and 2026-09-18 an unpinned `cs-coverage`
could not parse its own cobertura output. Because the check ran as a step of
the pull-request lane, every pull request in this repository was blocked on a
failure that had nothing to say about the change under review and that no pull
request could fix. A lane that cannot contact CodeScene cannot be stopped by
CodeScene.

Both lanes must measure the same thing, or the baseline the trunk writes is not
the baseline a pull request should be compared against.

The shared CV-005 contract library holds that shape. `make check-cv005` runs
`cv005-contracts check`, from the `leynos/shared-actions` package
`packages/cv005-contracts`, at the full commit named by `CV005_CONTRACTS_REF`
in the Makefile, and CI runs it as its own step. A fix to the rules is a pin
bump. The target needs `uv`, which fetches the Python 3.13 the library runs
under, and `make test-workflow-contracts` runs it before this repository's own
contracts. The library's suite proves each rule in both directions, so this
repository keeps no copy of the readers or the refusal cases. What it holds:

- No workflow a pull request can reach names a CodeScene action or host, runs
  `cs-coverage`, carries `CS_ACCESS_TOKEN` at any scope, or forwards every
  secret with `secrets: inherit`. The reach is a closure through local calls,
  not a trigger list, and a call the reader cannot place is refused.
- The publisher uploads rather than checks, behind a ref guard read as a
  conjunction (a `||` is refused) and a check step whose one command is
  `echo "available=${{ secrets.CS_ACCESS_TOKEN != '' }}" >> "$GITHUB_OUTPUT"`.
  The token reaches `access-token` directly and is bound in no `env`, because
  the uploader is a composite action that hands a step's `env` to its nested
  steps. A guard on `env.CS_ACCESS_TOKEN != ''` would not do: with the binding
  deleted it is simply false, and the upload skips forever without failing
  anything.
- The publisher job declares `environment: codescene`, which admits deployments
  from `main` alone, and no other job does (`environment.placement`).
- The publisher's concurrency group is keyed on the ref and never cancels a
  running generation. The shared action saves a fresh baseline cache per
  successful push and later runs restore the newest match, so two overlapping
  pushes would let the older commit's baseline become the one every pull
  request is measured against. It is not a durable queue: GitHub keeps one
  pending run per group, so a newer push replaces an older pending one.
- Both lanes select the same `generate-coverage` inputs, both set
  `with-ratchet: 'true'`, and both use one shared-actions revision. The
  publisher's selection is pinned in `.github/cv005.toml` under `[selection]`,
  so a change made to both lanes at once is still a reviewed change. The
  pull-request lane declines the report artefact and the publisher keeps the
  action's default.
- The upload passes no checksum input. From shared-actions `f68e8e2e` the
  action pins `cs-coverage` through its own manifest and rejects a non-empty
  `installer-checksum`, and a workflow that reads or refreshes the retired
  `CODESCENE_CLI_SHA256` variable is refused. `get-codescene-sha.yml` is
  deleted for that reason, and the repository variable can be removed whenever
  convenient, because nothing reads it.

`.github/cv005.toml` carries this repository's parameters: `repository`, the
`[selection]` and `interpreter = "3.13"`. The interpreter makes the library
require `UV_PYTHON: '3.13'` on every `generate-coverage` step, set on the job
in both lanes, and hold that version inside `requires-python` (`>=3.12`),
because generate-coverage otherwise takes the `python3` that the latest
`setup-python` put on `PATH`, and a locked project sync refuses an interpreter
outside the range. The ratchet baseline key carries the interpreter
(`ratchet-baseline-<os>-py<major.minor>-`), so a lane on another Python would
miss its baseline rather than compare against the wrong one.

`tests/workflow_contracts/test_check_cv005_target.py` holds the target's wiring
(the pinned full commit, Python 3.13, the arguments, the parameters file and
failure propagation) without the network, and CI runs the real command as the
end-to-end check. The runner-label and lane-trigger contracts
(`test_runner_placement.py`, `test_lane_triggers.py` and their readers) stay
local too.

One fact remains this repository's own, in
`tests/workflow_contracts/test_coverage_lane_facts.py`. The pull-request lane
fetches no full Git history: the ratchet compares the measured percentage with
a stored baseline and reads no commits, and the full clone the lane once
requested dates from the CodeScene check step, which has left it. The library
has no clause for it, so the contract is proved over temporary sources as well
as this repository's workflow.

One known exception: a Dependabot pull request merged by the automerge workflow
uses `GITHUB_TOKEN`, whose merges fire no push event, so that commit publishes
no coverage until the next push or a dispatch on main.

`tests/workflow_contracts/` needs two development dependencies the library
itself does not. **PyYAML** (`pyyaml>=6.0.3`) parses the GitHub Actions
documents and **Hypothesis** (`hypothesis>=6.168.0`) generates the documents
the label readers are held to. Both are in the `dev` dependency group, so
`make build`, which runs `uv sync --group dev --locked`, installs them;
`uv sync --group dev --locked` on its own does as well. `make test` collects
the contracts, which is what makes them a gate rather than a convenience, and
`uv run --locked pytest tests/workflow_contracts` runs them alone. Running them
without those dependencies fails at import.

## Markdown formatting and linting

`make fmt` rewrites Markdown and `make check-fmt` verifies it, both by calling
`mdtablefix` directly over `--git --include-untracked`. That selection is the
tracked Markdown set plus anything new, so a document is neither missed because
it has not been committed yet nor rewritten twice. Both targets also pass
`$(MDTABLEFIX_RULES)`, which is
`--wrap --renumber --breaks --ellipsis --fences`: without those flags
`check-fmt` would pass files that `fmt` still wraps or renumbers, and the
80-column rule would go unenforced. The workflow contract asserts every one of
the flags in both targets, in the Makefile and in what Make expands and runs.
`make fmt` also runs `markdownlint-cli2 --fix`, because the two tools fix
different things and a contributor who ran only one would learn the rest from
CI.

The rules and exclusions live in `.markdownlint-cli2.jsonc`, copied verbatim
from the estate canon. A repository may add rules and globs alongside them; it
may not weaken one. An alternate file name does not count, because
`markdownlint-cli2` reads several and a repository carrying two would enforce
whichever it found first.

CI lints Markdown through `DavidAnson/markdownlint-cli2-action` pinned to a
full commit SHA, and nothing else may. The action's release carries the
linter's whole dependency graph, so nothing is resolved from the npm registry
while the gate is running: a moved tag or a registry outage cannot change what
the gate enforces without changing this repository. A `run:` step that invokes
the linter, or drives `make markdownlint`, is the defect this replaces.

Before this, CI installed `markdownlint-cli2` and then linted no Markdown at
any point, and the Makefile named `markdownlint`, which is a different program.
It resolved to nothing, so the local target ran `xargs` with no command and
exited zero having linted the empty set. A gate that reports success while
checking nothing is worse than no gate, because it is believed.

`tests/workflow_contracts/test_markdown_baseline.py` holds each of those facts,
and each is proved by removing the thing it asserts. It reads the Makefile
rather than running it, expanding variable references first: a contract
matching the literal text `$(MDLINT)` would pass with that variable pointing
anywhere at all.

## GitHub Actions runner placement

Repository-owned Linux lanes run on Ubicloud managed runners. Scheduled,
dispatch-only and `pull_request_target` work stays GitHub-hosted, where
public-repository minutes are free and where this migration has nothing to gain.

| Job                             | Trigger            | Ceiling |
| ------------------------------- | ------------------ | ------- |
| `ci.yml` `lint-test`            | pull request, push | 15 min  |
| `ci.yml` `falcon-minimum`       | pull request, push | 30 min  |
| `ci.yml` `build-dist`           | pull request, push | 15 min  |
| `release.yml` `check-version`   | tag push           | 30 min  |
| `release.yml` `build-wheels`    | tag push           | 30 min  |
| `release.yml` `attest`          | tag push           | 30 min  |
| `release.yml` `draft-release`   | tag push           | 30 min  |
| `release.yml` `publish-pypi`    | tag push           | 30 min  |
| `release.yml` `publish-release` | tag push           | 30 min  |

*Table: the lanes that run on Ubicloud.*

Everything else stays GitHub-hosted. `coverage-main.yml`'s `coverage-upload`
runs on `ubuntu-latest`, because a main coverage upload blocks no one's work.
`delayed-pr-comment.yml`'s `delay_and_comment` is dispatch-only.
`dependabot-automerge.yml`'s `automerge` calls a reusable workflow and declares
no runner of its own.

### Pull-request lanes use a fork-safe runner expression

A pull request from a fork cannot obtain an Ubicloud runner. `lint-test`,
`falcon-minimum` and `build-dist` serve pull requests, so a fixed
`ubicloud-standard-2` would leave a fork pull request queueing for a runner
that never arrives. A pull request Dependabot opened also takes the hosted arm:
hosted minutes cost nothing on a public repository, and Dependabot opens many
pull requests, which therefore build cold on the hosted pool. The guard tests
the pull request's author, not `github.actor`, because the actor is whoever
triggered the run, so a person pushing to a Dependabot branch would flip the
runner. All three jobs resolve their label from the head repository and the
author instead:

```yaml
runs-on: >-
  ${{ (github.event.pull_request.head.repo.fork
  || github.event.pull_request.user.login == 'dependabot[bot]')
  && 'ubuntu-latest' || 'ubicloud-standard-2' }}
```

The fork field takes three values. A pull request from a fork sets it to `true`
and takes the GitHub-hosted arm. A pull request from a branch of this
repository sets it to `false`. Any other event, `push` to `main` included,
carries no `pull_request` object at all, and GitHub evaluates the missing
property as an empty string. `false` and the empty string are both falsy, so
both reach Ubicloud; the distinction matters only because a reader who believed
non-fork pull requests left the field empty would conclude the expression had a
case it does not handle.

Two rules follow, and a green run demonstrates neither:

- Keep the continuation at the same indent as the first line. A continuation
  indented one level deeper keeps its line break, so the folded scalar parses
  to a label with a newline inside the expression. The document still parses,
  `actionlint` still passes, and GitHub evaluates the newline-bearing
  expression anyway.
- Do not copy the expression onto the remaining lanes. They trigger on a
  push or a tag, where `github.event.pull_request` is null, so the guard could
  never hold. A guard that cannot hold reads as protection and is not.

### Ceilings

An Ubicloud runner registers as a just-in-time self-hosted runner, so GitHub's
six-hour cap does not apply and an unbounded lane can run to the five-day
limit. Every lane that can reach Ubicloud therefore declares `timeout-minutes`.

The measured ceilings are sized from real runs rather than chosen:

| Run                                                                                                                      | Job               | Queue | Run time |
| ------------------------------------------------------------------------------------------------------------------------ | ----------------- | ----- | -------- |
| CI, pull request, 2026-09-17                                                                                             | `lint-test`       | 2 s   | 36 s     |
| CI, push, 2026-09-16                                                                                                     | `lint-test`       | 3 s   | 19 s     |
| Coverage (main), push, 2026-09-16                                                                                        | `coverage-upload` | 3 s   | 34 s     |
| Coverage (main), push, 2026-08-13                                                                                        | `coverage-upload` | 588 s | 30 s     |
| CI, PR, 2026-09-17, Ubicloud                                                                                             | `lint-test`       | 11 s  | 44 s     |
| [CI, PR #261, 2026-10-30, Ubicloud](https://github.com/leynos/falcon-pachinko/actions/runs/40990972737/job/123853021889) | `lint-test`       | 19 s  | 226 s    |

*Table: the runs the ceilings are sized from.*

Fifteen minutes is roughly four times the longest recorded run (226 s), which
leaves room for a cold cache and for Ubicloud's two vCPUs. `falcon-minimum` has
no recorded run yet; its thirty-minute ceiling gives the uncovered full suite
extra headroom. `build-dist` also has no recorded run, so its fifteen-minute
ceiling is provisional. The release lanes have no recorded runs either, so
their thirty-minute ceilings are provisional and set wide because a release
killed part-way is worse than one that runs long. `coverage-baseline` restores,
compares and saves two small files on the smallest runner, so its
fifteen-minute ceiling is provisional too. Re-size each lane after its third
Ubicloud run.

The 30 October PR run is the latest Ubicloud sample. It includes the current
`Run tests` and `Generate coverage` steps and supersedes the earlier 44 s
maximum. One sample does not justify changing the timeout, but its 226 s run
time remains within the current 15-minute ceiling.

The second coverage sample is the reason this repository is worth moving at
all. Its 588 s queue against a 30 s run is the queueing the migration targets;
the 19 s and 36 s lanes will be dominated by runner start-up either way.

### Contracts

`tests/workflow_contracts/` holds the rules above, and
`make test-workflow-contracts` runs them on their own. `make test` collects
them too, which is what makes them a gate rather than a convenience.

The action-reference reader checks workflow job and step `uses:` declarations
and composite action `runs.steps[*].uses` declarations. It discovers
`action.yml` and `action.yaml` manifests at any depth below `.github/actions`.
External GitHub Actions and reusable workflows must use a full 40-character
lowercase commit SHA; `uses: docker://…` references must use a SHA-256 digest.
Local `./` action references are exempt because they resolve within the
checked-out repository. Docker action `runs.image` metadata is outside this
`uses:` contract, and non-composite action manifests without `steps` remain
valid omissions. For actions with a verifiable release tag, keep that version
in a same-line `# vX.Y.Z` comment so Dependabot can update the SHA and comment
together. The `leynos/shared-actions` refs remain full-SHA pinned; their
referenced commits have no matching semantic-version release tags, so they have
no version comment. The Markdown lint action follows the same full-SHA rule and
keeps its exact release in a same-line `# vX.Y.Z` comment; see
[Markdown formatting and linting](#markdown-formatting-and-linting).

Before updating a pin, query the owning repository with
`gh api repos/OWNER/REPO/git/ref/tags/TAG`, and follow annotated tag objects
with `gh api repos/OWNER/REPO/git/tags/SHA` until the object is a commit.
Verify that an exact release tag in the same major version resolves to that
commit. Record the release, commit, and upstream evidence in the pull request;
never infer a SHA from an unverified version comment.

They need two development dependencies that the library itself does not.
**PyYAML** parses the GitHub Actions documents, and **Hypothesis** generates
the declarations the label readers are held to. Both are in the `dev`
dependency group, so `make build`, which runs `uv sync --group dev --locked`,
installs them; `uv sync --group dev --locked` on its own does as well. Running
`make test-workflow-contracts` or `make all` without them fails at import.

The readers take the directory they read rather than reaching for a module
global, and the rules that prove the readers pass a directory of their own. A
rule parametrized over `.github/workflows` can only show that the current files
pass, which they do whether or not the rule discriminates anything: a reader
tied to the wrong matrix key, or blind to a direct matrix axis, would leave
every such rule green. So the readers are driven over documents written for one
question each, and each of those documents is one the estate does not contain.

Every failure the reader can meet is translated into a named error: a directory
that cannot be listed, a file that cannot be read, one that is not UTF-8, one
that is not YAML, and one that is YAML but not a mapping. A contract that meets
any of them fails saying so, rather than surfacing an `OSError` from inside a
generator. A runner label the reader cannot parse is raised rather than
skipped, because a skipped label leaves the registry equality holding over a
smaller set than the estate uses, which is the one thing that equality exists
to refuse. The same holds one level up: a job that is not a mapping, and a
registry entry that is not a string, are refused rather than filtered out.

Workflows are parsed with `StrictLoader` from
`tests/workflow_contracts/strict_yaml.py`, a `SafeLoader` that refuses a
mapping repeating a key and a key that is itself a list or mapping. PyYAML
alone keeps the last of two equal keys without a word, so a job declaring
`runs-on` twice could carry a paid label in the discarded half and read as
hosted to every rule here.

`runs-on` is read by `tests/workflow_contracts/runs_on_forms.py` in all three
forms GitHub accepts: a label, a list of labels, and a mapping of `group` and
`labels`, where a runner group counts as a label because it is as billable and
selects a runner the same way. Any other shape is refused, not read as
declaring no runner, because a job that declares none drops out of the
placement, ceiling and registry rules at once. A job that calls a reusable
workflow declares nothing, since the called workflow places its own jobs.

A job's matrix is read only for the keys its `runs-on` names, and for each of
those both shapes are read: the axis the matrix declares as a list under the
key, and any `include` row carrying the same key. Reading every `os` in sight
would enter a test parameter named `os` into the labels in use and demand a
registration for a runner no job can request. Reading only `include` rows would
miss `matrix: {os: [ubuntu-latest, windows-latest]}` entirely, and leave its
labels unregistered. `tests/workflow_contracts/runner_matrix.py` holds that
reading. It follows a matrix reference only when the declaration is exactly one
`${{ matrix.<key> }}`: GitHub renders a composed declaration such as
`${{ matrix.os }}-${{ matrix.arch }}` into one label per combination, which is
none of the axis values, so the union of the axes would be the wrong answer and
the composed form is refused. An axis declared as an expression, an axis
nothing in the matrix supplies, and a value that is not a string are refused
for the same reason: the labels the job can run on would be unknown.

The ceilings and trigger filters in the tables above are restated in the
contracts rather than derived from the workflows. The rule that every Ubicloud
lane declares a ceiling says nothing about the number, so a ceiling widened to
six hours would pass it while leaving this guide's table wrong; the same holds
for `coverage-main.yml`'s `branches: [main]` and `release.yml`'s `v*.*.*` tags,
which carry the rest of the placement argument. All six release jobs use the
same 30-minute ceiling. Change a figure in a workflow and this guide in the
same commit, or the contract fails.

The registry in `.github/actionlint.yaml` is held to the labels actually in
use, in both directions: every label in use must be covered by an entry, and
every entry must cover at least one label in use. An entry is an exact label or
ends in `*`, as the estate's `ubicloud-*` does, and a wildcard stays in use
while any label matches it. A subset assertion would miss a registration that
outlived its last use, which reads as a provider still in play. The exemption
is a named set of GitHub-hosted labels rather than a provider prefix: a prefix
rule would silently exempt a second paid provider's labels, which is the
question the registry exists to ask.

The in-use set accounts for every workflow that declares a runner label. The
contract names the workflows the traversal must reach, so dropping one fails
there rather than silently shrinking what the registry is held to.

Two contracts read the `on:` block rather than the jobs, because the placement
rules rest on claims about events: that a fork can reach `lint-test`,
`falcon-minimum` and `build-dist`, and that no fork can reach the remaining
Ubicloud jobs. A contract reading only `runs-on` asserts the consequence and
never the premise, so a silent change to a trigger would leave the consequence
looking deliberate. Those contracts read the trigger block under the boolean key
`True`, because YAML 1.1 parses the bare word `on` that way; a contract
reading the string `"on"` finds nothing and passes on an empty mapping, which
is itself asserted.

## Publishing a release

Pull requests build an sdist and a wheel from it. The tag workflow attests
those distributions, publishes missing files through PyPI Trusted Publishing,
then reconciles and publishes the GitHub Release after comparing digests.
Follow the [release workflow guide](release-workflow.md) for versioning,
repository settings, tag creation, retries, and mismatch recovery.

## YAML lint

`make lint` runs `make yamllint` and `make actionlint` as prerequisites.
`make yamllint` runs `yamllint --strict` over every tracked `.yml` and `.yaml`
file, reading `.yamllint.yml`, which extends the estate base
`.yamllint-estate.yml` (a verbatim copy of the estate canon; do not edit it).
The base ignores Helm chart templates (`**/charts/**/templates/`), so a tracked
file there is passed to yamllint but not checked, and a local `ignore` in
`.yamllint.yml` replaces that entry rather than adding to it. Run it from the
repository root, because yamllint resolves `extends` against the current
directory. `make actionlint` checks the GitHub Actions workflows, accepting the
runner labels in `.github/actionlint.yaml`, and runs ShellCheck over their Bash
and `sh` `run:` scripts when it is on `PATH` (it skips PowerShell steps).

Install the tools locally at the versions CI uses:
`uv tool install yamllint==1.38.0`, and the `actionlint` 1.7.12 and
`shellcheck` 0.11.0 release binaries (a package manager's builds can differ and
change what the lint reports). CI installs the same pinned versions with the
`install-yaml-lint` action of `leynos/shared-actions` before it runs
`make lint`. The `YAMLLINT` and `ACTIONLINT` variables name the commands when
they are not on `PATH`.

## Running uv through the helper

Every `uv` call in the Makefile goes through `scripts/uv_gate.py`, a copy of
the helper in
[shared-actions](https://github.com/leynos/shared-actions/tree/main/uv_gate),
with one exception, which does not use the helper: the spelling baseline
requires typos-config-builder at a release tag to be called directly. The
helper cleans the environment, uses the global uv cache, runs offline first,
and goes online at most once, only when uv proves a cache entry, a managed
Python or a Git source is missing. The copy is vendored byte for byte and is
never edited in place: the concordat `uv-gate-baseline` rule audits its digest,
so the repository's file-length and scripting-stack conventions do not apply to
it, and Ruff excludes it. `make prepare` installs the locked environment, and
every gate that runs the project depends on it. A caller's `UV=/path/to/uv` is
honoured by putting that uv's directory on `PATH`, so the executable must be
named `uv`. A Git-sourced tool that is not cached yet needs uv 0.11.28 or
newer; with an older uv, running the tool once with `uvx` warms the cache.
`uv.lock` changes only through a manual `uv lock`; the gates never change it.
