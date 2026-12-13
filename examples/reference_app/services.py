"""Support services used by the reference application example.

The module exports the workspace and project models, the in-memory
``WorkspaceRepository`` and ``AuditTrail``, the header-based
``TokenAuthenticator`` and its ``AuthenticationError``, and the announcement
pipeline. ``Announcement`` is one queued event and ``AnnouncementFeed`` is the
queue the announcement worker consumes. The feed timestamps every publish with
an injectable monotonic clock so queue-to-delivery durations share one time
base.
"""

from __future__ import annotations

import asyncio
import dataclasses as dc
import logging
import time
import typing as typ

if typ.TYPE_CHECKING:
    import collections.abc as cabc

logger = logging.getLogger(__name__)

__all__ = [
    "Announcement",
    "AnnouncementFeed",
    "AuditTrail",
    "AuthenticationError",
    "Project",
    "Task",
    "TaskCreationParams",
    "TokenAuthenticator",
    "Workspace",
    "WorkspaceRepository",
]


@dc.dataclass(slots=True)
class Task:
    """Represents a single task tracked inside a project."""

    task_id: str
    title: str
    created_by: str
    assigned_to: str | None = None
    completed: bool = False


@dc.dataclass(slots=True)
class TaskCreationParams:
    """Parameter object capturing task creation details."""

    task_id: str
    title: str
    author: str
    assignee: str | None = None


@dc.dataclass(slots=True)
class Project:
    """Aggregate of tasks grouped under a logical project."""

    project_id: str
    name: str
    tasks: dict[str, Task]


@dc.dataclass(slots=True)
class Workspace:
    """Collection of projects owned by a workspace."""

    workspace_id: str
    name: str
    projects: dict[str, Project]


class WorkspaceRepository:
    """In-memory repository coordinating workspaces, projects, and tasks."""

    def __init__(self) -> None:
        """Create an empty workspace map guarded by an asyncio lock."""
        self._workspaces: dict[str, Workspace] = {}
        self._lock = asyncio.Lock()

    async def ensure_workspace(self, workspace_id: str) -> Workspace:
        """Return an existing workspace or create a new one."""
        async with self._lock:
            return self._get_or_create_workspace(workspace_id)

    async def ensure_project(self, workspace_id: str, project_id: str) -> Project:
        """Return a project, creating it and its parent workspace if needed."""
        async with self._lock:
            workspace = self._get_or_create_workspace(workspace_id)
            return self._get_or_create_project(workspace, project_id)

    async def add_task(
        self,
        workspace_id: str,
        project_id: str,
        params: TaskCreationParams,
    ) -> Task:
        """Store a new task and return it."""
        async with self._lock:
            project = self._ensure_project_locked(workspace_id, project_id)
            task = Task(
                task_id=params.task_id,
                title=params.title,
                created_by=params.author,
                assigned_to=params.assignee,
            )
            project.tasks[task.task_id] = task
            return task

    async def complete_task(
        self, workspace_id: str, project_id: str, task_id: str
    ) -> Task:
        """Mark ``task_id`` as completed and return it."""
        async with self._lock:
            project = self._ensure_project_locked(workspace_id, project_id)
            task = project.tasks[task_id]
            task.completed = True
            return task

    async def assign_task(
        self, workspace_id: str, project_id: str, task_id: str, assignee: str
    ) -> Task:
        """Assign ``task_id`` to ``assignee`` and return it."""
        async with self._lock:
            project = self._ensure_project_locked(workspace_id, project_id)
            task = project.tasks[task_id]
            task.assigned_to = assignee
            return task

    async def list_tasks(
        self,
        workspace_id: str,
        project_id: str,
        *,
        include_completed: bool = True,
    ) -> list[Task]:
        """Return a snapshot of tasks filtered by completion state."""
        async with self._lock:
            project = self._ensure_project_locked(workspace_id, project_id)
            tasks = list(project.tasks.values())

        return [
            dc.replace(task)
            for task in tasks
            if include_completed or not task.completed
        ]

    async def snapshot(self) -> dict[str, Workspace]:
        """Return a deep-ish copy of the repository contents for inspection."""
        async with self._lock:
            return {
                wid: Workspace(
                    workspace_id=workspace.workspace_id,
                    name=workspace.name,
                    projects={
                        pid: Project(
                            project_id=project.project_id,
                            name=project.name,
                            tasks={
                                tid: dc.replace(task)
                                for tid, task in project.tasks.items()
                            },
                        )
                        for pid, project in workspace.projects.items()
                    },
                )
                for wid, workspace in self._workspaces.items()
            }

    def _get_or_create_workspace(self, workspace_id: str) -> Workspace:
        """Return the named workspace, creating it; the caller must hold the lock."""
        if (workspace := self._workspaces.get(workspace_id)) is None:
            workspace = Workspace(
                workspace_id=workspace_id,
                name=workspace_id.replace("-", " ").title(),
                projects={},
            )
            self._workspaces[workspace_id] = workspace
        return workspace

    @staticmethod
    def _get_or_create_project(workspace: Workspace, project_id: str) -> Project:
        """Return the named project, creating it; the caller must hold the lock."""
        if (project := workspace.projects.get(project_id)) is None:
            project = Project(
                project_id=project_id,
                name=project_id.replace("-", " ").title(),
                tasks={},
            )
            workspace.projects[project_id] = project
        return project

    def _ensure_project_locked(self, workspace_id: str, project_id: str) -> Project:
        """Return the project, creating missing parents; the caller holds the lock."""
        workspace = self._get_or_create_workspace(workspace_id)
        return self._get_or_create_project(workspace, project_id)


class AuditTrail:
    """Simple async-friendly audit recorder used by the hooks."""

    def __init__(self) -> None:
        """Create an empty record list guarded by an asyncio lock."""
        self._records: list[dict[str, object]] = []
        self._lock = asyncio.Lock()

    @property
    def records(self) -> list[dict[str, object]]:
        """A copy of the recorded events."""
        return list(self._records)

    async def record(self, event: str, **metadata: object) -> dict[str, object]:
        """Append and return an audit entry describing ``event``."""
        record = {"event": event, "metadata": metadata}
        async with self._lock:
            self._records.append(record)
        return record

    async def associate_connection(
        self,
        records: cabc.Iterable[dict[str, object]],
        connection_id: str,
    ) -> None:
        """Add the accepted connection ID to its earlier hook records."""
        async with self._lock:
            for record in records:
                metadata = record.get("metadata")
                if isinstance(metadata, dict):
                    metadata["connection"] = connection_id


@dc.dataclass(frozen=True, slots=True)
class Announcement:
    """One queued announcement and its publish time, when the clock worked.

    ``enqueued_at`` is ``None`` when the injected clock failed at publication.
    Such an announcement is still delivered; it simply has no observable
    queue-to-delivery duration.
    """

    workspace_id: str
    payload: dict[str, object]
    enqueued_at: float | None


class AnnouncementFeed:
    """Async queue used by workers to broadcast state changes."""

    def __init__(
        self,
        clock: cabc.Callable[[], float] = time.monotonic,
    ) -> None:
        """Create the unbounded queue with its announcement timestamp clock."""
        self._queue: asyncio.Queue[Announcement] = asyncio.Queue()
        self._clock = clock

    @property
    def clock(self) -> cabc.Callable[[], float]:
        """The monotonic clock used to timestamp published announcements."""
        return self._clock

    def _enqueued_at(self) -> float | None:
        """Timestamp a publication, treating a clock fault as no timestamp."""
        try:
            return self._clock()
        except Exception:
            # Publication must not fail because telemetry lost its clock; the
            # announcement is delivered without a queue-to-delivery duration.
            logger.debug("Announcement feed clock failed", exc_info=True)
            return None

    async def publish(self, workspace_id: str, payload: dict[str, object]) -> None:
        """Publish ``payload`` for ``workspace_id`` subscribers."""
        await self._queue.put(
            Announcement(
                workspace_id=workspace_id,
                payload=payload,
                enqueued_at=self._enqueued_at(),
            )
        )

    async def next_event(self) -> Announcement:
        """Wait for the next announcement event."""
        return await self._queue.get()


#: Why a connection was refused. A fixed set, so an audit record or a counter
#: keyed on it cannot grow with whatever a caller sends.
type AuthenticationFailure = typ.Literal["unknown_workspace", "invalid_token"]


class AuthenticationError(PermissionError):
    """Raised when a connection presents invalid credentials.

    ``reason`` says which check refused it; the token itself is never kept.
    """

    def __init__(self, workspace_id: str, reason: AuthenticationFailure) -> None:
        """Record the refused workspace and reason, but never the presented token."""
        self.workspace_id = workspace_id
        self.reason: AuthenticationFailure = reason
        super().__init__(f"invalid token for workspace {workspace_id!r}")


class TokenAuthenticator:
    """Trivial header-based authenticator wired into global hooks."""

    def __init__(self, secrets: cabc.Mapping[str, str]) -> None:
        """Copy the secrets so later caller mutations cannot change checks."""
        self._secrets = dict(secrets)

    async def verify(self, workspace_id: str, token: str | None) -> None:
        """Ensure ``token`` matches the configured secret for the workspace.

        A workspace with no configured secret is rejected rather than allowed
        through: treating an unknown workspace as open would let any caller
        reach it without presenting a token at all.

        Raises
        ------
        AuthenticationError
            If the workspace has no configured secret, or the token does not
            match the configured one.
        """
        expected = self._secrets.get(workspace_id)
        if expected is None:
            raise AuthenticationError(workspace_id, "unknown_workspace")
        if token != expected:
            raise AuthenticationError(workspace_id, "invalid_token")
