# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Stable model handles: atomically swap complete clients, retain in-flight leases."""

from __future__ import annotations

from contextlib import contextmanager, nullcontext
from contextvars import ContextVar
from dataclasses import dataclass
from threading import Condition, RLock

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import ModelDisabled, ValidationError
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.security.types import reveal_secret
from jiuwen_memory.config.config_source import ConfigSource, ConfigSourceProducer
from jiuwen_memory.config.config_source_impl.dict_config_source import DictConfigSource
from jiuwen_memory.config.context import AssemblyContext
from jiuwen_memory.config.keys import resolve_instance_namespace
from jiuwen_memory.config.project import project_assembly_values

_SNAPSHOT = ContextVar("memory_host_snapshot", default=None)
_REQUEST_MODEL = ContextVar("memory_request_model", default=None)


def frozen_source(ctx: AssemblyContext) -> ConfigSource:
    values = project_assembly_values(ctx)
    for name, spec in ctx.namespaces.get("llm", {}).items():
        namespace = resolve_instance_namespace("llm", name, spec.params)
        for parameter, short in (
            ("llm_model", "model"),
            ("llm_base_url", "base_url"),
            ("llm_api_key", "api_key"),
        ):
            value = spec.params.get(parameter, ctx.globals.get(parameter))
            if value is not None:
                values[f"{namespace}.{short}"] = reveal_secret(value)
    return DictConfigSource(values)


@dataclass(eq=False)
class _Lease:
    model: LLM
    active: int = 0
    retired: bool = False


@dataclass(repr=False)
class _Pinned:
    source: ModelRuntimeSource
    context: AssemblyContext
    values: dict[str, str]
    leases: dict[ManagedLLM, _Lease] | None


def _close(model):
    close = getattr(model, "close", None)
    if callable(close):
        close()


def build_isolated_model(context, name):
    """Build a temporary model from an isolated snapshot without registering a handle."""
    fresh = AssemblyContext(globals=dict(context.globals), namespaces=dict(context.namespaces))
    ConfigSourceProducer.put("default", frozen_source(fresh), ctx=fresh)
    spec = fresh.lookup("llm", name)
    model = LlmProducer.build(spec.target, dict(spec.params), fresh, name=name)
    if not isinstance(model, LLM):
        raise ValidationError("model builder returned an invalid model")
    return model


class ManagedLLM(LLM):
    def __init__(self, source, model, name="default"):
        self.source = source
        self.name = name
        self.current = _Lease(model)

    @contextmanager
    def lease(self):
        with self.source.lock:
            if self.source.closed:
                raise ValidationError("managed model is closed")
            request = _REQUEST_MODEL.get()
            if request and request[:2] == (self.source, self.name) and not request[2].retired:
                lease = request[2]
            else:
                lease = self.source.lease_for(self)
            lease.active += 1
        try:
            yield lease.model
        finally:
            with self.source.lock:
                lease.active -= 1
                dispose = lease.retired and not lease.active
            if dispose:
                self.source.dispose(lease.model)

    def plugin_type(self):
        return PluginType.LLM

    def health(self):
        with self.lease() as model:
            model.health()

    @property
    def context_window(self) -> int | None:
        with self.lease() as model:
            return getattr(model, "context_window", None)

    @property
    def max_output_tokens(self) -> int | None:
        with self.lease() as model:
            return getattr(model, "max_output_tokens", None)

    @property
    def output_token_limit(self) -> int | None:
        with self.lease() as model:
            return getattr(model, "output_token_limit", None)

    def count_tokens(self, text: str) -> int | None:
        with self.lease() as model:
            counter = getattr(model, "count_tokens", None)
            return counter(text) if callable(counter) else None

    def chat(self, messages, **options):
        if self.source.host_managed and self.source.fetch("host.llm_enabled") == "false":
            raise ModelDisabled("MODEL_DISABLED")
        with self.lease() as model:
            return model.chat(messages, **options)


class ModelRuntimeSource(ConfigSource):
    """Only managed LLMs use frozen endpoints; original Prompt readers are untouched."""

    def __init__(self, fallback, context, version, *, host_managed=False):
        self.host_managed = host_managed
        self.fallback = fallback
        self.context = context
        self.version = version
        self.lock = RLock()
        self.models: dict[str, list[ManagedLLM]] = {}
        self.closed = False
        self.values = {}
        self.tasks = 0
        self.stopping = False
        self.drained = Condition(self.lock)
        self.cleanup_errors = []

    def lease_for(self, handle):
        """Called under the source lock. A handle can first appear after pinning."""
        snapshot = _SNAPSHOT.get()
        if not snapshot or snapshot.source is not self:
            return handle.current
        if snapshot.leases is not None and handle in snapshot.leases:
            return snapshot.leases[handle]
        lease = handle.current
        if snapshot.context is not self.context:
            lease = _Lease(self._build_current(snapshot.context, handle.name), retired=True)
        # A copied context can outlive its owner. Only the individual call owns that lease.
        if snapshot.leases is not None:
            lease.active += 1
            snapshot.leases[handle] = lease
        return lease

    def pin_job(self, *, inline: bool):
        """Only inline work shares the caller's admission and snapshot."""
        snapshot = _SNAPSHOT.get() if inline else None
        if snapshot and snapshot.source is self and snapshot.leases is not None:
            return nullcontext()
        return self.pin(background=True)

    @contextmanager
    def pin(self, *, background=False):
        """A single lease covers every call made during this request or job."""
        with self.lock:
            if self.closed or self.stopping:
                raise ValidationError("memory service is stopping")
            leases = {h: h.current for handles in self.models.values() for h in handles}
            for lease in leases.values():
                lease.active += 1
            self.tasks += int(background)
            snapshot = _Pinned(self, self.context, self.values, leases)
            token = _SNAPSHOT.set(snapshot)
        try:
            yield
        finally:
            _SNAPSHOT.reset(token)
            retired = []
            with self.lock:
                snapshot.leases = None
                for lease in leases.values():
                    lease.active -= 1
                    if lease.retired and not lease.active:
                        retired.append(lease.model)
            try:
                for model in retired:
                    self.dispose(model)
            finally:
                if background:
                    with self.drained:
                        self.tasks -= 1
                        self.drained.notify_all()

    def fetch(self, key):
        snapshot = _SNAPSHOT.get()
        view = snapshot if snapshot and snapshot.source is self else self
        if key in view.values or (self.host_managed and key.startswith("host.")):
            return view.values.get(key)
        context = view.context
        # Preserve original non-model readers. Expose current frozen endpoints for SDK reads.
        for name, spec in context.namespaces.get("llm", {}).items():
            namespace = resolve_instance_namespace("llm", name, spec.params)
            if key in {f"{namespace}.{field}" for field in ("model", "base_url", "api_key")}:
                return frozen_source(context).fetch(key)
        return self.fallback.fetch(key)

    def for_model(self):
        snapshot = _SNAPSHOT.get()
        view = snapshot if snapshot and snapshot.source is self else self
        return frozen_source(view.context)

    def build_model(self, name):
        """Construct late/nonshared handles from the entire current applied snapshot.

        The caller may still hold its original AssemblyContext. Do not mix that
        context's constructor defaults with the current endpoint projection.
        """
        with self.lock:
            if self.closed:
                raise ValidationError("managed model is closed")
            model = self._build_current(self.context, name)
            handle = ManagedLLM(self, model, name)
            self.models.setdefault(name, []).append(handle)
            return handle

    @staticmethod
    def _build_current(context, name):
        return build_isolated_model(context, name)

    @contextmanager
    def use_request_model(self, context, name):
        with self.lock:
            if self.closed:
                raise ValidationError("managed model is closed")
            lease = _Lease(self._build_current(context, name))
        token = _REQUEST_MODEL.set((self, name, lease))
        try:
            yield
        finally:
            _REQUEST_MODEL.reset(token)
            with self.lock:
                lease.retired = True
                dispose = not lease.active
            if dispose:
                self.dispose(lease.model)

    def apply(
        self, context, version, *, persist=None, values=None, retired_out: list[LLM] | None = None,
    ):
        """Let a managed host close unused clients after releasing its publication locks."""
        retired = [] if retired_out is None else retired_out
        try:
            with self.lock:
                if self.closed or version < self.version:
                    return False
                if version == self.version:
                    return True
                prepared = []
                try:
                    for name, handles in self.models.items():
                        if (
                            values is not None
                            and self.context.lookup("llm", name) == context.lookup("llm", name)
                        ):
                            continue
                        for handle in handles:
                            model = self._build_current(context, name)
                            prepared.append((handle, model))
                    if persist:
                        persist()
                except Exception:
                    retired.extend(model for _, model in prepared)
                    raise
                for handle, model in prepared:
                    old = handle.current
                    old.retired = True
                    handle.current = _Lease(model)
                    if not old.active:
                        retired.append(old.model)
                self.context = context
                if values is not None:
                    self.values = values
                self.version = version
            return True
        finally:
            if retired_out is None:
                for model in retired:
                    self.dispose(model)

    def dispose(self, model):
        try:
            _close(model)
        except Exception as error:
            # Applying a new client already succeeded. Report cleanup at Runtime shutdown,
            # rather than falsely claiming the active configuration was not applied.
            with self.lock:
                self.cleanup_errors.append(
                    RuntimeError("model client cleanup failed: " + type(error).__name__)
                )

    def close(self):
        retired = []
        with self.lock:
            if self.closed:
                return
            self.closed = True
            for handles in self.models.values():
                for handle in handles:
                    handle.current.retired = True
                    if not handle.current.active:
                        retired.append(handle.current.model)
        for model in retired:
            self.dispose(model)
        if self.cleanup_errors:
            raise ExceptionGroup("managed model client cleanup failed", self.cleanup_errors)
