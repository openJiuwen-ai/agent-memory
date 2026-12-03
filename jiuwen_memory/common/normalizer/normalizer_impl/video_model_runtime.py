"""Atomic video model generations, pinned for the duration of each video."""

from contextlib import contextmanager
from threading import RLock

from jiuwen_memory.common.errors import ValidationError
from jiuwen_memory.common.log import get_logger


def embedding_configured(context):
    spec = context.namespaces.get("embedder", {}).get("default")
    if spec is None:
        return False

    def value(key):
        return spec.params.get(key, context.globals.get(key))

    if spec.target == "openai":
        if any(
            str(value(key)).strip() == "unconfigured"
            for key in ("embedder_model", "embedder_base_url")
        ):
            return False
        return bool(value("embedder_base_url") or value("embedder_api_key"))
    if spec.target == "bge_m3":
        return bool(value("embedder_bge_m3_model") or "BAAI/bge-m3")
    return spec.target not in {"none", "noop", "identity", ""}


class VideoModelState:
    def __init__(self, vision, asr):
        self.lock = RLock()
        self.current = (vision, asr)
        self.enabled = (True, True)
        self.closed = False
        self.owned = []
        self.active = {}

    @contextmanager
    def lease(self):
        with self.lock:
            ports = self.current
            if ports is None:
                raise ValidationError("video model runtime is closed")
            if not all(self.enabled):
                raise ValidationError("video understanding or ASR is disabled")
            self.active[id(ports)] = self.active.get(id(ports), 0) + 1
        try:
            yield ports
        finally:
            with self.lock:
                self.active[id(ports)] -= 1
                if not self.active[id(ports)]:
                    self.active.pop(id(ports))
                self._collect()

    def set_enabled(self, enabled):
        with self.lock:
            if self.closed:
                raise ValidationError("video model runtime is closed")
            self.enabled = enabled

    def publish(self, ports, enabled=None):
        with self.lock:
            if self.closed:
                raise ValidationError("video model runtime is closed")
            self.current = ports
            if enabled is not None:
                self.enabled = enabled
            self.owned.append(ports)
            self._collect()

    def _collect(self):
        for ports in self.owned[:]:
            if ports is self.current or id(ports) in self.active:
                continue
            for port in ports:
                close = getattr(port, "close", None)
                if close:
                    try:
                        close()
                    except Exception:
                        get_logger(__name__).warning("Retired video client cleanup failed")
            self.owned.remove(ports)

    def close(self):
        with self.lock:
            self.closed = True
            self.current = None
            self._collect()


class VideoModelUpdates:
    def __init__(self, context):
        self.context = context
        self.states = set()
        self.lock = RLock()
        self.closed = False

    def close(self):
        with self.lock:
            self.closed = True
            for state in self.states:
                state.close()

    def prepare(self, values, *, allow_deferred=False):
        # Hold the shutdown barrier until the store commits and the caller publishes or aborts.
        self.lock.acquire()
        try:
            if self.closed:
                raise ValidationError("video model runtime is closed")
            if allow_deferred and not self._targets() and not any(
                spec.new_instance
                for spec in self.context.namespaces.get("normalizer", {}).values()
            ):
                # A fresh host can persist its first configuration before restart.
                self.lock.release()
                return None
            return self._prepare(values)
        except Exception:
            self.lock.release()
            raise

    def _targets(self):
        from jiuwen_memory.common.normalizer.base import NormalizerProducer

        targets = []
        for name in self.context.namespaces.get("normalizer", {}):
            normalizer = NormalizerProducer.get_cached(name, ctx=self.context)
            if normalizer is not None:
                targets.extend(normalizer.video_targets())
        return list(dict.fromkeys(targets))

    @property
    def available(self):
        with self.lock:
            return not self.closed and len(self._targets()) == 1

    @property
    def enabled(self):
        with self.lock:
            return {
                name: all(state.enabled[index] for state in self.states)
                for index, name in enumerate(("vision", "asr"))
            }

    def configure_enabled(self, values):
        with self.lock:
            flags = tuple(values.get(name, {}).get("enabled", True) for name in ("vision", "asr"))
            targets = self._targets()
            if not targets and not all(flags):
                raise ValidationError("disabled video models require a shared video route")
            for target in targets:
                target.model_state.set_enabled(flags)
                self.states.add(target.model_state)

    def check_enabled(self):
        if not all(self.enabled.values()):
            raise ValidationError("video understanding or ASR is disabled")

    def prepare_enabled(self, values):
        self.lock.acquire()
        try:
            if self.closed:
                raise ValidationError("video model runtime is closed")
            targets = self._targets()
            if len(targets) != 1:
                raise ValidationError("runtime toggles require one shared video route")
            state = targets[0].model_state
            flags = tuple(values.get(name, {}).get("enabled", True) for name in ("vision", "asr"))
            updates = self

            class PreparedEnabled:
                finished = False

                def close(self):
                    if not self.finished:
                        self.finished = True
                        updates.lock.release()

                def publish(self):
                    try:
                        state.set_enabled(flags)
                        updates.states.add(state)
                    finally:
                        self.close()

            return PreparedEnabled()
        except Exception:
            self.lock.release()
            raise

    def _prepare(self, values):
        from jiuwen_memory.common.llm.base import LlmProducer
        from jiuwen_memory.common.normalizer.normalizer_impl.video_asr import VideoAsrProducer
        from jiuwen_memory.config.context import AssemblyContext

        targets = self._targets()
        if not targets:
            raise ValidationError(
                "no shared video route is active for hot update; restart required"
            )
        fresh = AssemblyContext(globals=dict(self.context.globals))
        vision, asr = values["vision"], values["asr"]
        model = LlmProducer.build(
            "openai",
            {
                "llm_model": vision["model"],
                "llm_base_url": vision["base_url"],
                "llm_api_key": vision["api_key"],
            },
            fresh,
        )
        try:
            service = VideoAsrProducer.build(
                asr.get("provider", "openai_transcription"),
                {
                    "asr_model": asr["model"],
                    "asr_base_url": asr["base_url"],
                    "asr_api_key": asr["api_key"],
                },
                fresh,
            )
        except Exception:
            model.close()
            raise
        # Each normalizer owns its clients; normally there is one routed video instance.
        if len(targets) != 1:
            model.close()
            close = getattr(service, "close", None)
            if close:
                close()
            raise ValidationError("hot video settings require one video route")
        state = targets[0].model_state
        self.states.add(state)

        class Prepared:
            finished = False

            def finish(self):
                if not self.finished:
                    self.finished = True
                    updates.lock.release()

            def publish(self):
                try:
                    state.publish((model, service), tuple(values[name].get("enabled", True)
                                                        for name in ("vision", "asr")))
                except Exception:
                    self.close()
                    raise
                self.finish()

            def close(self):
                if self.finished:
                    return
                try:
                    model.close()
                    close = getattr(service, "close", None)
                    if close:
                        close()
                finally:
                    self.finish()

        updates = self
        return Prepared()
