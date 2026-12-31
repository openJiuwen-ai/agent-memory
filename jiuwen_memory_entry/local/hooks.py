# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Recall for the local hooks (F17 D8): project, binding and pending-turn decisions.

Host adapters only translate events; every handoff decision (project resolution,
binding selection, pending-record creation, recall budget) lives here.
"""

from __future__ import annotations

import asyncio
import dataclasses
import hashlib
import json
import logging
import threading
import time
import uuid
from collections.abc import Callable
from concurrent.futures import Future
from contextvars import copy_context
from dataclasses import dataclass, field
from enum import Enum
from typing import Literal, Protocol

from jiuwen_memory.api import (
    BatchWriteItem,
    ConflictError,
    Context,
    ContinuityRecovery,
    ContinuityWrite,
    DisclosureLevel,
    LifecycleState,
    MemoryRef,
    PermissionDeniedError,
    Scope,
    TaskRequest,
    ValidationError,
    WriteIncompleteError,
    read_personal_record,
)
from jiuwen_memory_adapter.autoswarm import conversation as autoswarm_conversation
from jiuwen_memory_entry.core.profiles import AGENT_EXPERIENCE_TOP_K
from jiuwen_memory_entry.local.capture_filter import (
    build_turn_content,
    clean_answer,
    strip_context_blocks,
)
from jiuwen_memory_entry.local.turns import (
    Operation,
    PendingTurn,
    Selection,
    TurnKey,
    TurnStore,
    scene_route,
)

RECALL_TIMEOUT_SECONDS = 2.0
PROFILE_RECALL_TIMEOUT_SECONDS = 0.5
TASK_CLASSIFY_TIMEOUT_SECONDS = 3.0
TERMINAL_OPERATION_STATUSES = frozenset({"committed", "rejected", "stopped", "expired"})
_EXPERIENCE_ATTEMPTS = 3
logger = logging.getLogger(__name__)
VIEW_BYTE_LIMIT = 16 * 1024
DEFAULT_TOP_K = 10
_OPERATION_LOCKS: dict[str, threading.Lock] = {}
_OPERATION_LOCKS_GUARD = threading.Lock()


@dataclass(frozen=True)
class TaskProfileOptions:
    """Bounded execution options for enriching bound-task recall with user profile."""

    profile_executor: RecallExecutor
    dreaming_executor: RecallExecutor
    bind_collective: Callable | None = None


@dataclass(frozen=True)
class SceneRecallQuery:
    """Target scope, scene payload, and prompt for ordinary Swarm scene recall."""

    scope: Scope
    scene: dict
    query: str
    top_k: int | None = None


@dataclass(frozen=True)
class SceneRecallOptions:
    """Bounded execution options for ordinary Swarm scene recall."""

    profile_executor: RecallExecutor
    summary_executor: RecallExecutor
    space_executor: RecallExecutor
    profile_timeout: float
    bind_collective: Callable | None = None
    shared_project: bool = False


class HookScene(Protocol):
    """Host-supplied strategy for scene payloads and ordinary turn memory."""

    def parse_scene(self, value: object) -> dict:
        ...

    def resolve_recall_project(self, scene: dict) -> str:
        ...

    def scene_scope(self, actor: Scope, project: str, scene: dict) -> Scope:
        ...

    async def recall_scene(
        self,
        api,
        security,
        request: SceneRecallQuery,
        options: SceneRecallOptions,
    ) -> str:
        ...

    def start_task_profile(
        self, api, security, scope: Scope, scene: dict, options: TaskProfileOptions,
    ) -> Callable[[float], list[dict]]:
        ...

    def build_scene_write(self, scope, scene, prompt, answer, sources) -> tuple[str, dict]:
        ...


def _operation_lock(local_op_id: str) -> threading.Lock:
    """One lock per operation across every HookService instance in this process."""
    with _OPERATION_LOCKS_GUARD:
        return _OPERATION_LOCKS.setdefault(local_op_id, threading.Lock())


def _forget_operation_lock(local_op_id: str) -> None:
    """Drop an operation's lock after an attempt so a long-lived service does not grow.

    The state is persisted before this runs, so a concurrent caller that creates a fresh
    lock re-reads the record and acts on the latest status.
    """
    with _OPERATION_LOCKS_GUARD:
        _OPERATION_LOCKS.pop(local_op_id, None)


@dataclass(frozen=True)
class InstallPolicy:
    """The caller's installation, resolved from the token and install record."""

    install_id: str
    connector_id: str
    capture: Literal["off", "task", "all"]
    fixed_project: str | None
    projects: tuple[str, ...]
    org: str
    actor: Scope | None = None
    host: str = ""
    connected: bool = False


@dataclass(frozen=True)
class RecallRequest:
    host_session_id: str
    turn_id: str
    prompt: str
    project: str | None = None
    selection: Selection | None = None
    duty: str | list[str] | None = None
    top_k: int | None = None
    scene: dict | None = None


@dataclass(frozen=True)
class CaptureRequest:
    host_session_id: str
    turn_id: str
    prompt: str
    answer: str
    project: str | None = None
    sources: list[dict] | None = None
    scene_route: str | None = None
    steps: list[dict] | None = None
    user_input: bool = False


@dataclass
class CaptureResult:
    status: Literal[
        "committed", "partial", "unknown", "rejected", "conflict", "not_written",
        "unconfirmed", "stopped",
    ]
    local_op_id: str = ""
    event_id: str = ""
    refs: list[dict] = field(default_factory=list)
    operation_id: str = ""
    reason: str = ""
    next_actions: list[str] = field(default_factory=list)


@dataclass
class RecallResult:
    status: Literal["ok", "need_project", "need_selection", "unbound"]
    view: dict | None = None
    candidates: list[dict] = field(default_factory=list)
    notice: str | None = None


def _jsonable(value):
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        return {key: _jsonable(item) for key, item in dataclasses.asdict(value).items()}
    if isinstance(value, Enum):
        return value.value
    if hasattr(value, "__dict__") and not isinstance(value, type):
        return {str(key): _jsonable(item) for key, item in vars(value).items()}
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    if isinstance(value, (list, tuple)):
        return [_jsonable(item) for item in value]
    return value


class _PendingRecall:
    """In-flight bounded recall task whose wait can share a caller deadline."""

    def __init__(self, future: Future) -> None:
        self._future = future

    def wait(self, timeout: float):
        try:
            return self._future.result(timeout=max(0.0, timeout))
        except BaseException:  # noqa: BLE001 - recall never propagates to the host
            return None


class RecallExecutor:
    """Bounded execution for recall search.

    A timeout ends the wait, not the worker; the semaphore caps how many slow searches
    can be alive at once, and ``close`` drains the current runtime's workers before its
    API is closed.
    """

    def __init__(self, max_workers: int = 4, *, drain_timeout: float = 2.0) -> None:
        self._slots = threading.BoundedSemaphore(max_workers)
        self._active: set[threading.Thread] = set()
        self._lock = threading.Lock()
        self._closed = False
        self._drain_timeout = drain_timeout

    def _submit(self, functions, *, defer_start_errors: bool = False):
        with self._lock:
            if self._closed:
                return None
            acquired = 0
            for _ in functions:
                if not self._slots.acquire(blocking=False):
                    for _ in range(acquired):
                        self._slots.release()
                    return None
                acquired += 1
            futures = [Future() for _ in functions]
            threads = []
            try:
                for function, future in zip(functions, futures, strict=True):
                    def target(function=function, future=future) -> None:
                        failed = False
                        outcome = None
                        try:
                            outcome = function()
                        except BaseException as exc:  # noqa: BLE001 - transferred through Future
                            failed = True
                            outcome = exc
                        finally:
                            with self._lock:
                                self._active.discard(threading.current_thread())
                                self._slots.release()
                        if failed:
                            future.set_exception(outcome)
                        else:
                            future.set_result(outcome)

                    threads.append(threading.Thread(
                        target=copy_context().run,
                        args=(target,),
                        daemon=True,
                    ))
            except BaseException:
                for _ in range(acquired):
                    self._slots.release()
                raise
            for future, thread in zip(futures, threads, strict=True):
                self._active.add(thread)
                try:
                    thread.start()
                except BaseException as exc:
                    self._active.discard(thread)
                    self._slots.release()
                    if defer_start_errors:
                        future.set_exception(exc)
                        continue
                    if isinstance(exc, RuntimeError):
                        return None
                    raise
            return futures

    def start(self, function) -> _PendingRecall | None:
        futures = self._submit((function,))
        return None if futures is None else _PendingRecall(futures[0])

    def run(self, function, timeout: float):
        pending = self.start(function)
        return None if pending is None else pending.wait(timeout)

    def try_submit_pair(self, first, second) -> tuple[Future, Future] | None:
        """Start both searches or neither and return their independent outcomes."""
        futures = self._submit((first, second), defer_start_errors=True)
        if futures is None:
            return None
        return futures[0], futures[1]

    def close(self, *, wait: bool = False) -> None:
        with self._lock:
            self._closed = True
            active = list(self._active)
        deadline = None if wait else time.monotonic() + self._drain_timeout
        for thread in active:
            if thread is threading.current_thread():
                continue
            remaining = None if deadline is None else deadline - time.monotonic()
            if remaining is not None and remaining <= 0:
                break
            thread.join(remaining)


_SWARM_TASK_LOCKS = tuple(threading.Lock() for _ in range(64))


def _swarm_task_lock(connector: str, session_id: str):
    return _SWARM_TASK_LOCKS[hash((connector, session_id)) % len(_SWARM_TASK_LOCKS)]


class HookService:
    def __init__(
        self,
        api,
        turns: TurnStore,
        policy: InstallPolicy,
        *,
        experience_enabled: bool = False,
        default_top_k: int = DEFAULT_TOP_K,
        timeout: float = RECALL_TIMEOUT_SECONDS,
        executor: RecallExecutor | None = None,
        profile_executor: RecallExecutor | None = None,
        summary_executor: RecallExecutor | None = None,
        space_executor: RecallExecutor | None = None,
        bind_collective=None,
        scene_backend: HookScene | None = None,
        shared_project_recall_allowed: Callable[[object, Scope], bool] | None = None,
        classify_task_document: Callable[..., str] | None = None,
        write_captured_task_document: Callable | None = None,
        write_captured_user_profile: Callable | None = None,
    ) -> None:
        self._api = api
        self._turns = turns
        self._policy = policy
        self._experience_enabled = experience_enabled
        self._default_top_k = default_top_k
        self._timeout = timeout
        self._executor = executor or RecallExecutor()
        self._profile_executor = profile_executor or RecallExecutor(max_workers=2)
        self._summary_executor = summary_executor or RecallExecutor(max_workers=2)
        self._space_executor = space_executor or RecallExecutor(max_workers=2)
        self._bind_collective = bind_collective
        self._scene_backend = scene_backend
        self._shared_project_recall_allowed = shared_project_recall_allowed
        self._classify_task_document = classify_task_document
        self._write_captured_task_document = write_captured_task_document
        self._write_captured_user_profile = write_captured_user_profile

    def _require_scene(self) -> HookScene:
        if self._scene_backend is None:
            raise ValidationError("Hook scenes are not supported by this installation")
        return self._scene_backend

    def complete_swarm_task(
        self, security, project: str, session_id: str, task_id: str, turn_id: str, reason: str,
    ) -> dict:
        """Save completion intent; capture commits the final memory before closing."""
        if not turn_id or self._policy.capture not in {"task", "all"}:
            raise ValidationError("task completion requires a captured host turn")
        key = TurnKey(self._policy.connector_id, project, session_id, turn_id)
        with _swarm_task_lock(self._policy.connector_id, session_id):
            pending = self._turns.get_pending(key)
            if pending is None or pending.task_id != task_id:
                raise ConflictError(
                    "task", message="bind the task in this turn before completing it",
                )
            invalid = self._binding_invalid(security, project, pending)
            if invalid:
                raise ConflictError("task", message=invalid)
            self._turns.request_task_completion(key, task_id, reason or "Task completed")
        return {
            "success": True,
            "status": "completion_pending",
            "task_id": task_id,
            "message": "已提交完成，系统将在本轮对话结束后自动更新任务状态。",
        }

    def bind_swarm_task(
        self, security, project: str, session_id: str, task_id: str, turn_id: str,
    ) -> dict:
        """Select one task for this Swarm conversation using the normal task permissions."""
        scope = Scope(org=self._policy.org, space=project)
        connector = self._policy.connector_id
        key = TurnKey(connector, project, session_id, turn_id)

        def request(operation, **fields):
            return self._api.continuity_task(
                scope, TaskRequest(operation, **fields), security=security,
            )

        def active(task):
            binding_ids = []
            for item in task.get("bindings", ()):
                if not item.get("active"):
                    continue
                if item.get("connector_id") != connector:
                    continue
                if item.get("context_id") != session_id:
                    continue
                binding_ids.append(item["binding_id"])
            return binding_ids

        def get(target):
            return request("get", task_id=target)

        def change(operation, target, **fields):
            return request(
                operation, task_id=target, expected_revision=get(target)["revision"],
                request_id=uuid.uuid4().hex, **fields,
            )["task"]

        def bind(target):
            return change("bind", target, connector_id=connector, context_id=session_id)

        with _swarm_task_lock(connector, session_id):
            pending = self._turns.get_pending(key)
            if pending is not None and pending.completion_reason is not None:
                raise ConflictError("turn", message="task completion is pending for this turn")
            if turn_id and self._turns.get_operation(key):
                raise ConflictError("turn", message="this turn already started writing memory")
            task = get(task_id)
            if task["state"] != "open":
                raise ConflictError("task", message="task is closed")
            matched = request("find", connector_id=connector, context_id=session_id)
            previous = {item["task_id"]: active(get(item["task_id"])) for item in matched["tasks"]}
            existing = active(task)
            created = not existing
            if created:
                task = bind(task_id)
            binding_id = active(task)[0]
            removed = set()
            capture_turn = bool(turn_id) and self._policy.capture in {"task", "all"}
            try:
                for target, bindings in previous.items():
                    for old_binding in bindings:
                        if target == task_id and old_binding == binding_id:
                            continue
                        change("unbind", target, binding_id=old_binding)
                        removed.add(target)
                if capture_turn:
                    if not self._turns.assign_pending_task(key, task_id, binding_id):
                        raise ConflictError(
                            "turn", message="this turn already started writing memory",
                        )
            except Exception:
                # The registry commits each task separately. Restore the prior
                # conversation links before removing a newly created one.
                try:
                    for target in sorted(removed):
                        if not active(get(target)):
                            bind(target)
                    if created:
                        change("unbind", task_id, binding_id=binding_id)
                except Exception as recovery_error:
                    raise ConflictError(
                        "task", message="task switch could not restore all previous bindings",
                    ) from recovery_error
                raise

            if task_id in removed:
                task = get(task_id)
            return {
                "status": "switched" if removed else "bound" if created else "already_bound",
                "task_id": task_id,
                "binding_id": binding_id,
                "turn_capture_assigned": capture_turn,
                "revision": task["revision"],
                "task": task,
            }

    def recall(
        self, security, request: RecallRequest, *, include_tasks: bool = True,
    ) -> RecallResult:
        """Hosts managing task continuity separately can request only ordinary recall."""
        project = self._resolve_project(request)
        if project is None:
            return RecallResult(
                "need_project",
                notice="this install serves several projects; pass one explicitly",
            )
        if not include_tasks:
            return self._recall_ordinary(security, request, project, [])
        scope = Scope(org=self._policy.org, space=project)
        tasks = self._find(scope, security, request)
        candidates = [self._candidate(task) for task in tasks]
        matches = [task for task in tasks if task.get("binding_id")]
        if request.selection is not None:
            wanted = (request.selection.task_id, request.selection.binding_id)
            selected = []
            for task in tasks:
                current = (task.get("task_id"), task.get("binding_id"))
                if current == wanted:
                    selected.append(task)
            if not selected:
                raise ValidationError("the selected task is not bound to this session")
            self._turns.set_selection(request.selection)
            matches = selected
        elif len(matches) > 1:
            saved = self._turns.get_selection(
                self._policy.connector_id, project, request.host_session_id
            )
            if saved is not None:
                saved_key = (saved.task_id, saved.binding_id)
                narrowed = []
                for task in matches:
                    current = (task.get("task_id"), task.get("binding_id"))
                    if current == saved_key:
                        narrowed.append(task)
                matches = narrowed or matches

        if len(matches) == 1:
            task_id = str(matches[0]["task_id"])
            binding_id = str(matches[0]["binding_id"])
            deadline = time.monotonic() + self._timeout
            profile_timeout = min(PROFILE_RECALL_TIMEOUT_SECONDS, self._timeout / 2)
            collect_profile = self._start_task_profile(security, project, request)
            view = self._search(security, scope, request, task_id=task_id)
            if collect_profile is not None and (view is None or isinstance(view, dict)):
                remaining = min(profile_timeout, max(0.0, deadline - time.monotonic()))
                try:
                    entries = collect_profile(time.monotonic() + remaining)
                except Exception:  # noqa: BLE001 - profile failure preserves task recall view
                    entries = []
                if entries:
                    base_view = (
                        view
                        if isinstance(view, dict)
                        else {
                            "items": [],
                            "gaps": [
                                {
                                    "code": "search_timeout",
                                    "message": "task recall timed out",
                                    "blocking": False,
                                }
                            ],
                        }
                    )
                    view = self._merge_task_profile(base_view, entries)
            if (
                self._policy.capture in {"task", "all"}
                and not (request.scene or {}).get("background")
            ):
                injected = [
                    str(item.get("content", ""))
                    for item in (view or {}).get("items") or []
                    if isinstance(item, dict)
                ]
                self._turns.put_pending(
                    TurnKey(self._policy.connector_id, project, request.host_session_id,
                            request.turn_id),
                    task_id,
                    binding_id,
                    request.prompt,
                    injected=injected, scene=request.scene,
                )
            return RecallResult("ok", view=view)
        if len(matches) > 1:
            return RecallResult(
                "need_selection",
                candidates=[self._candidate(task) for task in matches],
                notice="this session is bound to several tasks; choose one explicitly",
            )
        return self._recall_ordinary(security, request, project, candidates)

    def _recall_ordinary(self, security, request, project, candidates) -> RecallResult:
        scope = self._ordinary_scope(project, request.scene)
        if request.scene:
            backend = self._require_scene()
            shared_project = bool(
                self._shared_project_recall_allowed is not None
                and self._shared_project_recall_allowed(security, scope)
            )
            text = self._executor.run(
                lambda: asyncio.run(backend.recall_scene(
                    self._api,
                    security,
                    SceneRecallQuery(
                        scope=scope,
                        scene=request.scene,
                        query=request.prompt,
                        top_k=request.top_k,
                    ),
                    SceneRecallOptions(
                        profile_executor=self._profile_executor,
                        summary_executor=self._summary_executor,
                        profile_timeout=min(PROFILE_RECALL_TIMEOUT_SECONDS, self._timeout / 2),
                        bind_collective=self._bind_collective,
                        space_executor=self._space_executor,
                        shared_project=shared_project,
                    ),
                )),
                self._timeout,
            )
            safe_text = (text or "").encode("utf-8")[:VIEW_BYTE_LIMIT].decode("utf-8", "ignore")
            view = {"text": safe_text}
            # Keep the exact recall block as one filter value. Splitting rendered
            # Markdown into lines makes short entries (for example "OK" or "1")
            # globally remove unrelated text from the assistant's answer.
            injected = (safe_text,) if safe_text else ()
        else:
            deadline = time.monotonic() + self._timeout
            profiles = lessons = None
            if self._policy.host and self._policy.host != "jiuwenswarm":
                profiles = self._profile_executor.start(
                    lambda: self._ordinary_profiles(security, project, request, deadline),
                )
                if self._experience_enabled:
                    lessons = self._space_executor.start(
                        lambda: self._project_experiences(security, project, request),
                    )
            view = self._search(security, scope, request, task_id=None, ordinary=True)
            # Rank profiles with ordinary hits, then append independently ranked experiences.
            top_k = request.top_k or self._default_top_k
            for supplement, merge_limit in ((profiles, top_k), (lessons, None)):
                if supplement is None or view is None:
                    continue
                remaining = max(0.0, deadline - time.monotonic())
                entries = supplement.wait(min(PROFILE_RECALL_TIMEOUT_SECONDS, remaining))
                view = self._merge_task_profile(view, entries, top_k=merge_limit)
            injected = tuple(
                item.get("content", "") for item in (view or {}).get("items", [])
                if isinstance(item, dict)
            )
        prompt = strip_context_blocks(request.prompt)
        if self._policy.capture == "all" and prompt and not (request.scene or {}).get("background"):
            key = TurnKey(
                self._policy.connector_id, project, request.host_session_id, request.turn_id,
            )
            self._turns.put_pending(
                key, "", "", prompt, injected=injected, scene=request.scene,
            )
        return RecallResult(
            "unbound", view=view, candidates=candidates,
            notice="this turn may be saved as ordinary memory" if self._policy.capture == "all"
            else "this session is not bound to a task; this turn will not be saved",
        )

    def _project_recall_scope(self, security, project: str) -> Scope | None:
        actor = security.auth.actor
        if actor != self._policy.actor or actor.org != self._policy.org:
            return None
        if security.auth.delegation_id or not (actor.user or actor.agent):
            return None
        return Scope(org=actor.org, space=project) if project in self._policy.projects else None

    def _project_experiences(self, security, project, request):
        scope = self._project_recall_scope(security, project)
        if scope is None:
            return []
        limit = min(AGENT_EXPERIENCE_TOP_K, request.top_k or self._default_top_k)
        result = self._api.search(
            request.prompt, Context(scope, {"memory_type": "experience"}), security=security,
            filters={"system_metadata.memory_type": "experience",
                     "system_metadata.is_credential": {"ne": "true"}},
            top_k=limit,
            disclosure=DisclosureLevel.L2,
        )
        return [_jsonable(item) for item in result.items[:limit]]

    def _ordinary_profiles(self, security, project: str, request: RecallRequest, deadline: float):
        """Read installation and shared project profiles within the ordinary recall budget."""
        profiles = []
        if self._policy.host == "autoswarm":
            profiles = autoswarm_conversation.recall_user_profile(self._api, security, project)
        return [*profiles, *self._project_profiles(security, project, request, deadline)]

    def _project_profiles(self, security, project: str, request: RecallRequest, deadline: float):
        """Supplement ordinary recall only with this install's pure project-scope profiles."""
        scope = self._project_recall_scope(security, project)
        if scope is None:
            return []
        actor = security.auth.actor
        author = f"user:{actor.user}" if actor.user else f"agent:{actor.agent}"
        filters = {
            "system_metadata.author_principal": author,
            "system_metadata.memory_class": "user_profile",
            "system_metadata.is_credential": {"ne": "true"},
        }
        # Document search may span sessions. Restrict top-k to IDs read from the exact
        # project scope, then recheck the current authorization and record before injection.
        page = self._api.list(scope, security=security, filters=filters, limit=10000)
        ids = {unit.id for unit in page.items if unit.scope == scope}
        if not ids or time.monotonic() >= deadline:
            return []
        result = self._api.search(
            request.prompt, Context(scope, {"coords": {"project": project}}), security=security,
            top_k=request.top_k or self._default_top_k,
            filters={**filters, "unit_id": {"in": sorted(ids)}},
        )
        entries = []
        for hit in result.items:
            if time.monotonic() >= deadline:
                break
            if hit.unit_id not in ids:
                continue
            unit = read_personal_record(self._api, scope, hit.unit_id, security=security)
            if unit.scope != scope or unit.lifecycle is not LifecycleState.ACTIVE:
                continue
            metadata = unit.system_metadata
            if (
                metadata.get("author_principal") == author
                and metadata.get("memory_class") == "user_profile"
                and str(metadata.get("is_credential")).strip().lower() != "true"
            ):
                entries.append({"unit_id": unit.id, "score": hit.score, "content": unit.content})
        return entries

    def _start_task_profile(
        self, security, project: str, request: RecallRequest,
    ) -> Callable[[float], list[dict]] | None:
        """Start non-credential USER.md and Dreaming reads on separate bounded executors."""
        if (
            self._scene_backend is None
            or not request.scene
            or request.scene.get("background")
        ):
            return None
        try:
            ordinary_scope = self._ordinary_scope(project, request.scene)
            options = TaskProfileOptions(
                profile_executor=self._profile_executor,
                dreaming_executor=self._summary_executor,
                bind_collective=self._bind_collective,
            )
            return self._scene_backend.start_task_profile(
                self._api, security, ordinary_scope, request.scene, options
            )
        except Exception:  # noqa: BLE001 - hook recall degrades to no-profile rather than failing
            return None

    @staticmethod
    def _merge_task_profile(
        view: dict, entries: list[dict] | None, *, top_k: int | None = None,
    ) -> dict:
        """Return a trimmed view copy enriched with deduplicated supplemental entries."""
        if not entries:
            return view
        items = view.get("items")
        if not isinstance(items, list):
            return view
        merged_items = list(items)
        seen_ids = {
            str(item.get("unit_id", ""))
            for item in merged_items
            if isinstance(item, dict) and item.get("unit_id")
        }
        seen_contents = {
            str(item.get("content", "")).strip()
            for item in merged_items
            if isinstance(item, dict) and item.get("content")
        }
        added = False
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            unit_id = str(entry.get("unit_id", ""))
            content = str(entry.get("content", "")).strip()
            if not content or content in seen_contents:
                continue
            if unit_id and unit_id in seen_ids:
                continue
            if unit_id:
                seen_ids.add(unit_id)
            seen_contents.add(content)
            merged_items.append(entry)
            added = True
        if not added:
            return view
        if top_k is not None:
            merged_items.sort(key=lambda item: item.get("score") or 0, reverse=True)
            merged_items = merged_items[:top_k]
        return _trim_view({**view, "items": merged_items})

    def _ordinary_scope(self, project: str, scene: dict | None) -> Scope:
        actor = self._policy.actor or Scope(org=self._policy.org)
        if scene:
            return self._require_scene().scene_scope(actor, project, scene)
        if self._policy.host == "autoswarm":
            return autoswarm_conversation.project_scope(actor, project)
        return dataclasses.replace(actor, space=project)

    def _resolve_project(self, request: RecallRequest) -> str | None:
        if request.project:
            if request.project not in self._policy.projects:
                raise ValidationError("this install is not connected to that project")
            return request.project
        if self._policy.fixed_project:
            return self._policy.fixed_project
        if len(self._policy.projects) == 1:
            return self._policy.projects[0]
        return None

    def _find(
        self, scope: Scope, security, request: RecallRequest, *, candidates: bool = True,
    ) -> list[dict]:
        result = self._api.continuity_task(
            scope,
            TaskRequest(
                "find",
                connector_id=self._policy.connector_id,
                context_id=request.host_session_id,
            ),
            security=security,
        )
        tasks = list(result.get("tasks") or [])
        for task in tasks:
            task["binding_id"] = self._active_binding(
                scope, security, task["task_id"], request.host_session_id
            )
            if not task["binding_id"]:
                raise ValidationError("the session binding could not be confirmed; recall again")
        if tasks:
            return tasks
        if candidates and request.prompt.strip():
            matches = self._api.continuity_task(
                scope,
                TaskRequest("find", query=request.prompt),
                security=security,
            )
            return list(matches.get("tasks") or [])
        return []

    def _active_binding(self, scope: Scope, security, task_id: str, host_session_id: str) -> str:
        """Resolve the session's active binding; ``find`` only reports the task."""
        record = self._api.continuity_task(
            scope, TaskRequest("get", task_id=task_id), security=security
        )
        for binding in record.get("bindings") or []:
            if (
                binding.get("connector_id") == self._policy.connector_id
                and binding.get("context_id") == host_session_id
                and binding.get("active")
            ):
                return str(binding.get("binding_id", ""))
        return ""

    @staticmethod
    def _candidate(task: dict) -> dict:
        return {
            "task_id": task.get("task_id", ""),
            "title": task.get("title", ""),
            "description": task.get("description", ""),
            "state": task.get("state", ""),
            "match_type": task.get("match_type", ""),
        }

    # -- capture -------------------------------------------------------------- #

    def capture(self, security, request: CaptureRequest) -> CaptureResult:
        if self._policy.host == "jiuwenswarm":
            with _swarm_task_lock(self._policy.connector_id, request.host_session_id):
                return self._capture(security, request)
        return self._capture(security, request)

    @staticmethod
    def _capture_route(
        supplied: str | None, pending: PendingTurn | None, existing: Operation | None,
    ) -> str:
        if existing:
            expected = existing.scene_route
        elif pending is None:
            return ""
        elif pending.task_id and not pending.scene and not pending.route_required:
            # Explicit bind can create a task pending without an initial scene recall.
            return supplied or ""
        else:
            expected = scene_route(pending.scene)
        if pending and pending.route_required and not supplied:
            raise ConflictError("turn", message="ambiguous capture requires a scene route")
        if supplied is not None and supplied != expected:
            raise ConflictError("turn", message="capture does not match the recalled scene")
        return expected

    def _capture(self, security, request: CaptureRequest) -> CaptureResult:
        recall = RecallRequest(
            host_session_id=request.host_session_id, turn_id=request.turn_id,
            prompt=request.prompt, project=request.project,
        )
        project = self._resolve_project(recall)
        if project is None:
            return CaptureResult("not_written", reason="project undetermined")
        key = TurnKey(
            self._policy.connector_id, project, request.host_session_id, request.turn_id
        )
        pending = self._turns.get_pending(key)
        existing = self._turns.get_operation(key)
        route = self._capture_route(request.scene_route, pending, existing)
        # The host's Stop payload usually has no prompt: use the text recall saved.
        prompt = request.prompt.strip() or (pending.user_text if pending else "")
        content = build_turn_content(
            prompt, request.answer, injected=pending.injected if pending else ()
        )
        # Identity of a retry is the answer being captured, not the pending prompt row
        # (which expires first) and not a reconstruction of the frozen content (which
        # would hide a different answer). Optional sources are left out for the same
        # reason: a retry may no longer carry them.
        digest = self._digest(request.answer, project)
        if existing is not None:
            return self._replay(security, existing, digest)
        if self._policy.capture not in {"task", "all"}:
            # A pending row may have been created before the user switched capture off;
            # a late Stop must not start a new operation from it. Existing operations
            # were already handled above and keep their query/idempotency semantics.
            return CaptureResult(
                "not_written", reason="capture is off; the pending turn was not written"
            )
        if pending is None:
            # Recall can fail before it records a pending turn (for example, a
            # temporary scene-read authorization error). Do not lose a short,
            # explicit user profile fact already delivered by the trusted host.
            fact = autoswarm_conversation.explicit_user_profile_fact(prompt)
            if not self._can_capture_user_profile(request) or not fact:
                return CaptureResult("not_written", reason="no pending turn for this session")
            pending = PendingTurn(
                key=key, task_id="", binding_id="", user_text=fact,
                expires_at=time.time() + 60,
            )
        if pending.task_id:
            reason = self._binding_invalid(security, project, pending)
            if reason:
                return CaptureResult("rejected", reason=reason)
            frozen = {
                "content": content,
                "project": project,
                "task_id": pending.task_id,
                "binding_id": pending.binding_id,
                "event_id": self._event_id(key),
                "digest": digest,
            }
            if pending.completion_reason is not None:
                frozen["task_completion"] = {
                    "request_id": "complete-" + self._event_id(key),
                    "reason": pending.completion_reason,
                }
            if self._policy.host == "jiuwenswarm" and self._write_captured_task_document:
                frozen["system_metadata"] = {"source_app": self._policy.host, "project": project}
        else:
            if self._policy.capture != "all":
                return CaptureResult("not_written", reason="ordinary capture is disabled")
            frozen = self._ordinary_write(project, pending, request)
            if frozen is None:
                return CaptureResult("not_written", reason="no eligible ordinary turn content")
        operation = Operation(
            local_op_id="op-" + uuid.uuid4().hex[:16],
            key=key,
            install_id=self._policy.install_id,
            actor=dict(self._actor()),
            task_id=pending.task_id,
            binding_id=pending.binding_id,
            event_id=self._event_id(key),
            digest=digest,
            status="prepared",
            request=frozen,
            scene_route=route,
            created_at=time.time(),
            request_expires_at=time.time() + 7 * 24 * 60 * 60,
            association_until=time.time() + 30 * 24 * 60 * 60,
        )
        try:
            created = self._turns.create_operation(operation)
        except Exception:
            # The operation record could not be persisted (locked or disk full): nothing
            # was attempted, so this is "unconfirmed", never "not written".
            return CaptureResult(
                "unconfirmed",
                reason="operation record could not be written; nothing was submitted",
                next_actions=["retry this turn later"],
            )
        if created.scene_route != route:
            raise ConflictError("turn", message="another scene already captured this turn")
        if created.local_op_id != operation.local_op_id:
            return self._replay(security, created, digest)
        return self._advance(security, created)

    def _can_capture_user_profile(self, request: CaptureRequest) -> bool:
        return (
            self._policy.host == "autoswarm" and request.user_input
            and bool(self._write_captured_user_profile)
        )

    def _ordinary_write(self, project, pending, request) -> dict | None:
        prompt = strip_context_blocks(pending.user_text)
        answer = clean_answer(request.answer, injected=pending.injected)
        if not prompt:
            return None
        scene = pending.scene
        actor = self._policy.actor
        profile_fact = None
        has_identity = actor and (actor.user or actor.agent)
        if self._can_capture_user_profile(request) and has_identity:
            profile_fact = autoswarm_conversation.explicit_user_profile_fact(prompt)
        if not answer and not profile_fact:
            return None
        coordinates = (scene or {}).get("coordinates")
        if profile_fact and actor:
            # User statements have their own profile scope within the installation.
            scope = Scope(org=actor.org, space=project, user=actor.user, agent=actor.agent)
            verb, payload = "add", {"content": profile_fact, "captured_user_profile": True}
            coordinates = None
        else:
            scope = self._ordinary_scope(project, scene)
            if scene:
                sources = self._ordinary_sources(prompt, answer, pending.injected, request.sources)
                verb, payload = self._require_scene().build_scene_write(
                    scope, scene, prompt, answer, sources,
                )
                metadata = payload.get("system_metadata")
                if isinstance(metadata, dict):
                    metadata["source_app"] = self._policy.host
            else:
                verb = "batch_add"
                payload = {
                    "items": [
                        {"content": prompt, "system_metadata": {"message_role": "user"}},
                        {"content": answer, "system_metadata": {"message_role": "assistant"}},
                    ],
                    # AutoSwarm's HTTP host can run without a configured extraction model.
                    "system_metadata": {
                        **(autoswarm_conversation.capture_metadata(project)
                           if self._policy.host == "autoswarm"
                           else {"infer": True, **({"source_app": self._policy.host}
                                                    if self._policy.host else {})}),
                    },
                    "tags": ["conversation"],
                }
        frozen = {
            "project": project, "scope": dataclasses.asdict(scope),
            "verb": verb, "payload": payload,
            "coordinates": coordinates,
        }
        if self._experience_enabled and request.steps:
            from jiuwen_memory_entry.local.trajectory import experience_write

            try:
                # Freeze only the scrubbed trajectory, never the raw tool events.
                frozen["experience"] = experience_write(self._policy.host, {
                    "prompt": prompt[:4096], "answer": answer[:4096], "steps": request.steps,
                }, from_hook=True)
            except (ValidationError, ValueError, TypeError, RecursionError) as exc:
                logger.warning(
                    "Invalid Hook experience skipped (%s)", type(exc).__name__,
                )
        return frozen

    @staticmethod
    def _ordinary_sources(prompt, answer, injected, sources) -> list[dict]:
        if sources:
            cleaned = []
            for source in sources:
                text = clean_answer(source["text"], injected=injected)
                if text:
                    cleaned.append({**source, "text": text})
            if cleaned:
                return cleaned
        return [
            {"id": "user", "role": "user", "text": prompt},
            {"id": "assistant", "role": "assistant", "text": answer},
        ]

    def _actor(self) -> dict:
        actor = self._policy.actor
        return dataclasses.asdict(actor) if actor is not None else {}

    def _digest(self, answer: str, project: str) -> str:
        # Deliberately independent of pending/task/binding and of the user prompt: a
        # Stop retry may no longer carry the prompt after the pending row expires, while
        # the answer is still what must be compared.
        payload = {"answer": answer, "org": self._policy.org, "project": project}
        return hashlib.sha256(
            json.dumps(payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()

    @staticmethod
    def _event_id(key: TurnKey) -> str:
        raw = "\0".join((key.connector, key.project, key.host_session_id, key.turn_id))
        return hashlib.sha256(raw.encode("utf-8")).hexdigest()[:32]

    def _binding_invalid(self, security, project: str, pending) -> str:
        record = self._api.continuity_task(
            Scope(org=self._policy.org, space=project),
            TaskRequest("get", task_id=pending.task_id),
            security=security,
        )
        if record.get("state") != "open":
            return "the task was closed before this turn was written"
        for binding in record.get("bindings") or []:
            if (
                binding.get("binding_id") == pending.binding_id
                and binding.get("active")
                and binding.get("connector_id") == self._policy.connector_id
            ):
                return ""
        return "the binding was revoked or replaced before this turn was written"

    def _replay(self, security, operation: Operation, digest: str) -> CaptureResult:
        if operation.digest != digest:
            return CaptureResult(
                "conflict",
                local_op_id=operation.local_op_id,
                reason="this turn was frozen with a different answer",
            )
        if operation.status in ("committed", "experience_pending"):
            receipt = operation.receipt or {}
            refs, operation_id = self._echo(
                security, list(receipt.get("refs") or []), str(receipt.get("operation_id", ""))
            )
            return CaptureResult(
                "committed",
                local_op_id=operation.local_op_id,
                event_id=operation.event_id,
                refs=refs,
                operation_id=operation_id,
                reason=("experience extraction pending"
                        if operation.status == "experience_pending" else ""),
            )
        if operation.status == "rejected":
            return CaptureResult(
                "rejected",
                local_op_id=operation.local_op_id,
                reason="the frozen write was rejected",
            )
        try:
            return self._advance_with_receipt(security, operation)
        except ValidationError as exc:
            return CaptureResult(
                "unconfirmed",
                local_op_id=operation.local_op_id,
                reason=str(exc),
                next_actions=["inspect the operation with the CLI, then retry"],
            )

    def _advance(
        self, security, operation: Operation, *, consult_receipt: bool = False
    ) -> CaptureResult:
        """Serialize advancement per operation so one turn never writes twice.

        The kernel receipt probe and the record update it drives run under the same lock
        as the write, so a concurrent capture cannot interleave between them.
        """
        lock = _operation_lock(operation.local_op_id)
        with lock:
            current = self._turns.get_operation_by_id(operation.local_op_id) or operation
            if current.status == "stopped":
                result = self._stopped_result(security, current)
            elif current.status == "experience_pending":
                result = self._advance_experience(security, current)
            elif current.status == "committed":
                receipt = current.receipt or {}
                refs, operation_id = self._echo(
                    security,
                    list(receipt.get("refs") or []),
                    str(receipt.get("operation_id", "")),
                )
                result = CaptureResult(
                    "committed",
                    local_op_id=current.local_op_id,
                    refs=refs,
                    operation_id=operation_id,
                )
            elif not current.task_id:
                result = self._advance_ordinary(security, current)
            else:
                kernel_receipt = self._receipt(current) if consult_receipt else None
                if kernel_receipt is not None:
                    result = self._from_receipt(security, current, kernel_receipt)
                else:
                    result = self._advance_locked(security, current)
        # Release by the persisted record status, not the returned status: "stopped" and
        # "expired" are record states that no CaptureResult carries. Dropping a lock while
        # the operation can still advance would let a third thread race on a fresh lock.
        final = self._turns.get_operation_by_id(operation.local_op_id)
        terminal = final is None or final.status in TERMINAL_OPERATION_STATUSES
        if terminal or (not final.task_id and final.status == "unconfirmed"):
            _forget_operation_lock(operation.local_op_id)
        return result

    def _advance_ordinary(self, security, operation: Operation) -> CaptureResult:
        frozen = operation.request
        if not frozen:
            return self._nonterminal(operation, "the ordinary write request has expired")
        scope = Scope(**frozen["scope"])
        verb = frozen["verb"]
        payload = frozen["payload"]
        if operation.status == "prepared":
            reason = self._ordinary_binding_invalid(security, operation)
            if reason:
                self._turns.update_operation(operation.local_op_id, status="rejected", request=None)
                return CaptureResult("rejected", local_op_id=operation.local_op_id, reason=reason)
        coords = frozen.get("coordinates")
        if coords:
            security = self._bind_collective(
                security, None, coords, verb, {"scope": frozen["scope"]},
            )
        operation_id = operation.event_id
        if operation.status != "prepared":
            collective_sources = (
                verb == "add"
                and isinstance(payload.get("system_metadata"), dict)
                and "sources" in payload["system_metadata"]
            )
            if collective_sources:
                self._turns.update_operation(operation.local_op_id, status="unconfirmed")
                return CaptureResult(
                    "unconfirmed",
                    local_op_id=operation.local_op_id,
                    reason=(
                        "collective team writes do not produce a kernel operation receipt; "
                        "the result cannot be confirmed and the write will not be resent"
                    ),
                    next_actions=["inspect the team memory before taking any manual action"],
                )
            receipt = self._api.operation_receipt(
                operation_id, scope, security=security,
            ) if self._api.supports_operation_receipt() else None
            result = None
            if receipt is not None:
                result = receipt.batch_result if verb == "batch_add" else receipt.units
            if result is None:
                self._turns.update_operation(operation.local_op_id, status="unconfirmed")
                return CaptureResult(
                    "unconfirmed", local_op_id=operation.local_op_id,
                    reason="ordinary write has no readable receipt",
                )
            return self._finish_ordinary(security, operation, result, verb)
        # A crash or exception after dispatch is ambiguous. Only a receipt can confirm it.
        self._turns.update_operation(operation.local_op_id, status="unknown")
        try:
            if verb == "batch_add":
                result = self._api.batch_add(
                    [BatchWriteItem(**item) for item in payload["items"]],
                    scope, security=security, operation_id=operation_id,
                    system_metadata=payload["system_metadata"], tags=payload["tags"],
                )
            elif payload.get("captured_user_profile"):
                writer = self._write_captured_user_profile
                if writer is None:
                    raise ValidationError("captured user profile writer is unavailable")
                result = writer(
                    payload["content"], scope, security=security, operation_id=operation_id,
                )
            else:
                result = self._api.add(
                    payload["content"], scope, security=security, operation_id=operation_id,
                    system_metadata=payload["system_metadata"],
                )
        except PermissionDeniedError:
            self._turns.update_operation(operation.local_op_id, status="rejected", request=None)
            raise
        except Exception as exc:  # noqa: BLE001 - recovery probes before reporting the result
            return CaptureResult(
                "unconfirmed", local_op_id=operation.local_op_id,
                reason=f"ordinary write failed: {type(exc).__name__}",
            )
        return self._finish_ordinary(security, operation, result, verb)

    def _ordinary_binding_invalid(self, security, operation: Operation) -> str:
        if self._policy.capture != "all":
            return "ordinary capture is disabled"
        key = operation.key
        scope = Scope(org=self._policy.org, space=key.project)
        request = RecallRequest(key.host_session_id, key.turn_id, "", project=key.project)
        if self._find(scope, security, request, candidates=False):
            return "task binding changed during this turn"
        return ""

    def _finish_ordinary(self, security, operation, result, verb) -> CaptureResult:
        if verb == "batch_add":
            outcomes = result.outcomes
            units = [unit for outcome in outcomes for unit in outcome.units]
            complete = all(not outcome.error for outcome in outcomes)
        else:
            units, complete = result, True
        refs = [_jsonable(MemoryRef.of(unit)) for unit in units]
        status = "committed" if complete else "unconfirmed"
        receipt = {"operation_id": operation.event_id, "refs": refs, "status": status}
        frozen = operation.request or {}
        if complete and frozen.get("experience"):
            # Persist the ordinary receipt and remaining work together. Recovery
            # can now finish the experience even if the process exits during add.
            pending = self._turns.update_operation(
                operation.local_op_id, status="experience_pending", receipt=receipt,
                request={"scope": frozen["scope"], "experience": frozen["experience"]},
            )
            if pending is not None:
                return self._advance_experience(security, pending)
        self._turns.update_operation(
            operation.local_op_id, status=status,
            receipt=receipt,
            **({"request": None} if complete else {}),
        )
        visible, operation_id = self._echo(security, refs, operation.event_id)
        return CaptureResult(
            status, local_op_id=operation.local_op_id, event_id=operation.event_id,
            refs=visible, operation_id=operation_id,
            reason="" if complete else "ordinary batch contains unsuccessful items",
        )

    def _matches_experience_source(self, operation: Operation, frozen: dict) -> bool:
        policy = self._policy
        if policy.capture != "all" or operation.actor != self._actor():
            return False
        if operation.install_id != policy.install_id:
            return False
        if operation.key.connector != policy.connector_id or frozen["scope"]["org"] != policy.org:
            return False
        source = frozen["experience"]["system_metadata"]["source_app"]
        return operation.key.project in policy.projects and source == policy.host

    def _advance_experience(self, security, operation: Operation) -> CaptureResult:
        """Retry only the supplementary write under the ordinary operation lock."""
        frozen = operation.request or {}
        receipt = dict(operation.receipt or {})
        write = frozen.get("experience")
        attempts = frozen.get("attempts", 0)
        outcome = "stopped"
        active = self._experience_enabled and write and operation.request_expires_at > time.time()
        if active and self._matches_experience_source(operation, frozen):
            scope = Scope(**frozen["scope"])
            op_id = f"{operation.event_id}-experience"
            try:
                self._turns.update_operation(
                    operation.local_op_id, request={**frozen, "attempts": attempts + 1},
                )
                previous = None
                if attempts and self._api.supports_operation_receipt():
                    previous = self._api.operation_receipt(op_id, scope, security=security)
                if previous is None:
                    if attempts >= _EXPERIENCE_ATTEMPTS:
                        raise ValidationError("experience retry limit reached")
                    units = self._api.add(
                        scope=scope, security=security, operation_id=op_id, **write,
                    )
                else:
                    units = previous.units
                outcome = "committed"
                receipt["experience_id"] = write["system_metadata"]["trajectory_id"]
                receipt["experience_org"] = scope.org
                receipt["experience_output"] = bool(units)
            except (PermissionDeniedError, ValidationError) as exc:
                logger.warning(
                    "Hook experience stopped (%s)", type(exc).__name__,
                )
            except Exception as exc:  # ordinary capture is already committed
                outcome = "pending" if attempts + 1 < _EXPERIENCE_ATTEMPTS else "failed"
                logger.warning(
                    "Hook experience %s (%s)", outcome, type(exc).__name__,
                )
        if outcome != "pending":
            self._turns.update_operation(
                operation.local_op_id, status="committed", request=None,
                receipt={**receipt, "experience_status": outcome},
            )
        refs, operation_id = self._echo(security, receipt["refs"], operation.event_id)
        return CaptureResult(
            "committed", local_op_id=operation.local_op_id, event_id=operation.event_id,
            refs=refs, operation_id=operation_id,
            reason="" if outcome == "committed" else f"experience extraction {outcome}",
        )

    def _advance_locked(self, security, operation: Operation) -> CaptureResult:
        if not operation.request:
            return self._nonterminal(operation, "the original write request was discarded")
        frozen = operation.request
        scope = Scope(org=self._policy.org, space=frozen["project"])
        metadata = frozen.get("system_metadata")
        write_document = self._write_captured_task_document
        if metadata is not None and write_document is None:
            return self._nonterminal(operation, "task document writer is unavailable")
        if metadata is not None and "memory_class" not in metadata:
            result = None
            classify = self._classify_task_document
            if classify is not None:
                result = self._executor.run(
                    lambda: classify(
                        strip_context_blocks(frozen["content"]), scope, security=security,
                    ),
                    TASK_CLASSIFY_TIMEOUT_SECONDS,
                )
            category = (
                "long_term_memory"
                if isinstance(result, str) and result.strip() == "long_term_memory"
                else "daily_memory"
            )
            metadata = {**metadata, "memory_class": category}
            # Persist before dispatch: the kernel fingerprints metadata along with the event.
            try:
                saved = self._turns.update_operation(
                    operation.local_op_id, request={**frozen, "system_metadata": metadata}
                )
            except Exception:  # noqa: BLE001 - no write was dispatched
                saved = None
            if saved is None:
                return self._nonterminal(operation, "could not freeze task document metadata")
        try:
            write = write_document if metadata is not None else self._api.add
            units = write(
                frozen["content"],
                scope,
                security=security,
                system_metadata=metadata,
                continuity=ContinuityWrite(
                    frozen["task_id"], frozen["binding_id"], frozen["event_id"]
                ),
            )
        except WriteIncompleteError as exc:
            receipt = {
                "status": exc.status,
                "operation_id": exc.operation_id,
                "retry_action": exc.retry_action,
                "refs": [_jsonable(ref) for ref in exc.refs],
            }
            self._turns.update_operation(
                operation.local_op_id, status=exc.status, receipt=receipt
            )
            return CaptureResult(
                exc.status,
                local_op_id=operation.local_op_id,
                refs=receipt["refs"],
                operation_id=exc.operation_id,
                reason="write is not confirmed; retry this turn to finish it",
            )
        except PermissionDeniedError:
            # Permission loss is a state transition, not a transport failure: let the
            # caller stop the operation instead of retrying forever.
            raise
        except Exception as exc:  # noqa: BLE001 - host must not be interrupted
            self._turns.update_operation(operation.local_op_id, status="unknown")
            return self._nonterminal(operation, f"write failed: {type(exc).__name__}")
        refs = [_jsonable(MemoryRef.of(unit)) for unit in units]
        kernel_operation_id = self._kernel_operation_id(operation)
        receipt = {
            "status": "committed",
            "operation_id": kernel_operation_id,
            "event_id": operation.event_id,
            "refs": refs,
        }
        completion = self._finish_task_completion(security, operation, receipt)
        if completion is not None:
            return completion
        self._turns.update_operation(
            operation.local_op_id, status="committed", receipt=receipt, request=None
        )
        visible, operation_id = self._echo(security, refs, kernel_operation_id)
        return CaptureResult(
            "committed",
            local_op_id=operation.local_op_id,
            event_id=operation.event_id,
            refs=visible,
            operation_id=operation_id,
        )

    def _finish_task_completion(self, security, operation, receipt) -> CaptureResult | None:
        completion = (operation.request or {}).get("task_completion")
        if completion is None:
            return None
        scope = Scope(org=self._policy.org, space=operation.key.project)
        task_was_open = False
        try:
            current = self._api.continuity_task(
                scope, TaskRequest("get", task_id=operation.task_id), security=security,
            )
            if current["state"] != "closed":
                task_was_open = True
                self._api.continuity_task(
                    scope,
                    TaskRequest(
                        "close", task_id=operation.task_id, binding_id=operation.binding_id,
                        expected_revision=current["revision"], **completion,
                    ),
                    security=security,
                )
        except PermissionDeniedError:
            stopped_receipt = {
                **receipt,
                "completion_status": "permission_denied",
                "completion_error": "PermissionDeniedError",
                "task_state": "open" if task_was_open else "unknown",
                "stop_reason": (
                    "final memory was saved, but task completion was denied; task remains open"
                    if task_was_open else
                    "final memory was saved, but permission denied task status verification"
                ),
            }
            self._turns.update_operation(
                operation.local_op_id,
                status="stopped",
                receipt=stopped_receipt,
                request=None,
            )
            return self._stopped_result(security, operation, stopped_receipt)
        except Exception as exc:  # noqa: BLE001 - recovery retries closure, never the memory write
            self._turns.update_operation(
                operation.local_op_id, status="partial", receipt=receipt,
            )
            return self._nonterminal(operation, f"task completion pending: {type(exc).__name__}")
        return None

    def _kernel_operation_id(self, operation: Operation) -> str:
        project = str((operation.request or {}).get("project", ""))
        try:
            receipt = self._api.continuity_receipt_status(
                Scope(org=self._policy.org, space=project),
                operation.task_id,
                operation.binding_id,
                operation.event_id,
            )
        except Exception:  # noqa: BLE001 - a missing probe must not fail the write
            return ""
        return str(getattr(receipt, "operation_id", "")) if receipt else ""

    def retry(self, security, local_op_id: str) -> CaptureResult:
        """Advance a frozen operation without recomputing its digest (service recovery).

        The kernel receipt is consulted first: after a permission change a prepared write
        may already have executed, so retrying blindly could write twice. The probe is
        read-only and the local service is the trusted caller (D8).
        """
        operation = self._turns.get_operation_by_id(local_op_id)
        if operation is None:
            raise ValidationError("unknown operation")
        if operation.install_id != self._policy.install_id:
            raise ValidationError("the operation belongs to another install")
        if operation.status == "stopped":
            _forget_operation_lock(local_op_id)
            return self._stopped_result(security, operation)
        if operation.status == "rejected":
            return CaptureResult(
                "rejected", local_op_id=local_op_id, reason="the frozen write was rejected"
            )
        return self._advance_with_receipt(security, operation)

    def _advance_with_receipt(self, security, operation: Operation) -> CaptureResult:
        return self._advance(security, operation, consult_receipt=True)

    def _receipt(self, operation: Operation):
        """Read what the kernel already did; ``None`` means "no record, safe to write"."""
        if not operation.request:
            return None
        probe = getattr(self._api, "continuity_receipt_status", None)
        if probe is None:
            return None
        scope = Scope(org=self._policy.org, space=str(operation.request.get("project", "")))
        try:
            return probe(scope, operation.task_id, operation.binding_id, operation.event_id)
        except Exception as exc:  # noqa: BLE001 - fail closed: never write after a failed probe
            raise ValidationError(
                f"kernel receipt lookup failed ({type(exc).__name__}); write not attempted"
            ) from exc

    def _from_receipt(self, security, operation: Operation, receipt) -> CaptureResult:
        status = str(getattr(receipt, "status", "unknown"))
        refs = [
            dict(item) if isinstance(item, dict) else item
            for item in (getattr(receipt, "refs", None) or [])
        ]
        operation_id = str(getattr(receipt, "operation_id", ""))
        retry_action = str(getattr(receipt, "retry_action", ""))
        if status == "committed":
            completion = self._finish_task_completion(security, operation, {
                "status": "committed", "operation_id": operation_id, "refs": refs,
            })
            if completion is not None:
                return completion
            self._turns.update_operation(
                operation.local_op_id,
                status="committed",
                receipt={"status": "committed", "operation_id": operation_id,
                         "event_id": operation.event_id, "refs": refs},
                request=None,
            )
            _forget_operation_lock(operation.local_op_id)
            visible, echoed = self._echo(security, refs, operation_id)
            return CaptureResult(
                "committed",
                local_op_id=operation.local_op_id,
                refs=visible,
                operation_id=echoed,
            )
        self._turns.update_operation(
            operation.local_op_id,
            status=status,
            receipt={
                "status": status,
                "operation_id": operation_id,
                "refs": refs,
                "retry_action": retry_action,
            },
        )
        if retry_action and status in {"partial", "unknown"}:
            return self._retry_from_receipt(
                security, operation, refs, operation_id, retry_action
            )
        if status in TERMINAL_OPERATION_STATUSES:
            _forget_operation_lock(operation.local_op_id)
        # The caller may no longer be able to read what was written: echo only what the
        # current permissions allow.
        visible, echoed = self._echo(security, refs, operation_id)
        return CaptureResult(
            status,  # type: ignore[arg-type]
            local_op_id=operation.local_op_id,
            refs=visible,
            operation_id=echoed,
            reason="kernel receipt is not terminal; no retry action is available",
        )

    def _echo(
        self, security, refs: list[dict], operation_id: str
    ) -> tuple[list[dict], str]:
        """Echo refs only while the caller can still read every written unit (D8)."""
        for ref in refs:
            scope = ref.get("scope") or {}
            try:
                self._api.get(
                    str(ref.get("unit_id", "")), Scope(**scope), security=security
                )
            except Exception:  # noqa: BLE001 - unauthorized must not break the turn
                return [], ""
        return refs, operation_id

    def _stopped_result(
        self, security, operation: Operation, receipt: dict | None = None
    ) -> CaptureResult:
        receipt = receipt or operation.receipt or {}
        refs, operation_id = self._echo(
            security,
            list(receipt.get("refs") or []),
            str(receipt.get("operation_id", "")),
        )
        task_completion_denied = (
            receipt.get("completion_status") == "permission_denied"
            and receipt.get("status") == "committed"
        )
        reason = (
            str(receipt.get("stop_reason") or "task completion was denied after memory commit")
            if task_completion_denied else
            str(receipt.get("stop_reason") or "operation was stopped")
        )
        return CaptureResult(
            "stopped",
            local_op_id=operation.local_op_id,
            event_id=operation.event_id,
            refs=refs,
            operation_id=operation_id,
            reason=reason,
        )

    def _retry_from_receipt(
        self,
        security,
        operation: Operation,
        refs: list[dict],
        operation_id: str,
        retry_action: str,
    ) -> CaptureResult:
        """Follow the kernel's retry_action; permission loss stops instead of looping."""
        scope = Scope(
            org=self._policy.org,
            space=str((operation.request or {}).get("project", "")),
        )
        try:
            if retry_action == "recover_then_retry" and operation_id:
                memory_refs = []
                for item in refs:
                    if not isinstance(item, dict):
                        continue
                    if not (item.get("unit_id") and item.get("content_digest")):
                        continue
                    memory_refs.append(MemoryRef.parse(item))
                if memory_refs:
                    self._api.continuity_recover(
                        scope,
                        security=security,
                        recovery=ContinuityRecovery(
                            kind="event", operation_id=operation_id, refs=memory_refs
                        ),
                    )
            # Already inside _advance's per-operation lock; re-acquiring would deadlock.
            return self._advance_locked(security, operation)
        except (PermissionDeniedError, ValidationError) as exc:
            self._turns.update_operation(
                operation.local_op_id,
                status="stopped",
                receipt={
                    "status": "stopped",
                    "operation_id": operation_id,
                    "refs": refs,
                    "retry_action": retry_action,
                    "reason": type(exc).__name__,
                    "stop_reason": (
                        "write permission is no longer valid; only receipt checks remain"
                    ),
                },
            )
            _forget_operation_lock(operation.local_op_id)
            stopped = self._turns.get_operation_by_id(operation.local_op_id) or operation
            return self._stopped_result(security, stopped)

    @staticmethod
    def _nonterminal(operation: Operation, reason: str) -> CaptureResult:
        if time.time() > operation.association_until:
            return CaptureResult(
                "unconfirmed",
                local_op_id=operation.local_op_id,
                reason="the turn association expired; only status can be queried",
            )
        return CaptureResult(
            "unconfirmed",
            local_op_id=operation.local_op_id,
            reason=reason,
            next_actions=(["recover with the original operation id, then retry the turn"]
                          if operation.task_id else []),
        )

    def _search(self, security, scope: Scope, request: RecallRequest, *, task_id=None,
                ordinary: bool = False):
        top_k = request.top_k or self._default_top_k
        base_filters: dict[str, object] = {"system_metadata.is_credential": {"ne": "true"}}
        base_kwargs: dict[str, object] = {}
        if task_id:
            base_kwargs["task_id"] = task_id
        if request.duty and not ordinary:
            base_kwargs["duty"] = request.duty
        if ordinary and self._policy.host == "autoswarm":
            base_filters.update(autoswarm_conversation.recall_filters(scope.space))

        def search(target: Scope):
            # The task stays in the installation space. Only document recall uses scene coordinates.
            project = target.space
            if task_id and request.scene:
                project = self._require_scene().resolve_recall_project(request.scene)
            extensions = {"coords": {"project": project}} if project else {}
            filters = dict(base_filters)
            if target.space and target == Scope(org=target.org, space=target.space):
                filters["system_metadata.memory_class"] = {
                    "not_in": ["team_memory", "user_profile"]
                }
            return _jsonable(self._api.search(
                request.prompt, Context(target, extensions), security=security,
                top_k=top_k, filters=filters, **base_kwargs,
            ))

        def recall():
            project_scope = Scope(org=scope.org, space=scope.space)
            if not ordinary or scope == project_scope:
                return search(scope)
            try:
                view = search(scope)
            except PermissionDeniedError:
                return search(project_scope)
            # Preserve ordinary project memories written before Hook captured
            # conversations in the installation's own scope.
            try:
                project_view = search(project_scope)
            except PermissionDeniedError:
                return view
            items = view["items"]
            seen = {item.get("unit_id") for item in items}
            items.extend(item for item in project_view["items"] if item.get("unit_id") not in seen)
            items.sort(key=lambda item: item.get("score") or 0, reverse=True)
            view["items"] = items[:top_k]
            return view

        # A context manager would join the worker on exit and defeat the timeout; the
        # bounded executor caps slow backends and is drained with the runtime.
        result = self._executor.run(recall, self._timeout)
        if result is None:
            return None
        return _trim_view(result)


_BUDGET_EXHAUSTED_GAP = {
    "code": "budget_exhausted",
    "message": "recall byte budget exhausted",
    "blocking": False,
}


def _view_byte_size(view: dict) -> int:
    return len(json.dumps(view, ensure_ascii=False).encode("utf-8"))


def _with_budget_gap(gaps_value: object) -> list:
    gaps = list(gaps_value) if isinstance(gaps_value, list) else []
    has_budget_gap = any(
        isinstance(gap, dict) and gap.get("code") == "budget_exhausted"
        for gap in gaps
    )
    if not has_budget_gap:
        gaps.append(dict(_BUDGET_EXHAUSTED_GAP))
    return gaps


def _pop_list_field_to_fit(trimmed: dict, key: str) -> bool:
    values = trimmed.get(key)
    if not isinstance(values, list):
        return _view_byte_size(trimmed) <= VIEW_BYTE_LIMIT
    copied = list(values)
    trimmed[key] = copied
    while copied and _view_byte_size(trimmed) > VIEW_BYTE_LIMIT:
        copied.pop()
    return _view_byte_size(trimmed) <= VIEW_BYTE_LIMIT


def _trim_diagnostic_fields(trimmed: dict) -> bool:
    if _view_byte_size(trimmed) <= VIEW_BYTE_LIMIT:
        return True
    for key in ("trajectory", "view_meta"):
        if key in trimmed:
            trimmed.pop(key)
            if _view_byte_size(trimmed) <= VIEW_BYTE_LIMIT:
                return True
    return _pop_list_field_to_fit(trimmed, "paths")


def _trim_alert_fields(trimmed: dict) -> bool:
    if _pop_list_field_to_fit(trimmed, "errors"):
        return True
    gaps = trimmed.get("gaps")
    if isinstance(gaps, list):
        budget_gaps = [
            gap for gap in gaps if isinstance(gap, dict) and gap.get("code") == "budget_exhausted"
        ]
        other_gaps = [
            gap for gap in gaps
            if not (isinstance(gap, dict) and gap.get("code") == "budget_exhausted")
        ]
        while other_gaps and _view_byte_size(trimmed) > VIEW_BYTE_LIMIT:
            other_gaps.pop()
            trimmed["gaps"] = [*other_gaps, *budget_gaps]
    return _view_byte_size(trimmed) <= VIEW_BYTE_LIMIT


def _trim_view(view: dict) -> dict:
    if _view_byte_size(view) <= VIEW_BYTE_LIMIT:
        return view
    gaps = _with_budget_gap(view.get("gaps"))
    items = view.get("items")
    trimmed = {**view, "gaps": gaps}
    if isinstance(items, list):
        trimmed_items = list(items)
        trimmed["items"] = trimmed_items
    else:
        trimmed_items = None
    # 1. 先裁诊断与结构辅助字段，避免大 trajectory/view_meta/paths 挤掉高价值记忆
    if _trim_diagnostic_fields(trimmed):
        return trimmed
    # 2. 再从尾部裁剪 items，常规超预算时完整保留通道 errors 与业务 gaps
    if trimmed_items is not None:
        while trimmed_items and _view_byte_size(trimmed) > VIEW_BYTE_LIMIT:
            trimmed_items.pop()
        if _view_byte_size(trimmed) <= VIEW_BYTE_LIMIT:
            return trimmed
    # 3. 仅当 items 清空后仍超限时，再裁剪 errors 与非 budget_exhausted gaps
    if _trim_alert_fields(trimmed):
        return trimmed
    return {"items": [], "gaps": [dict(_BUDGET_EXHAUSTED_GAP)]}
