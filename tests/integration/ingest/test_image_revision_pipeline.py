"""Real add orchestration with deterministic model ports and actual image bytes."""

import asyncio
import json
from dataclasses import asdict
from threading import Event

import pytest
from PIL import Image

from jiuwen_memory.api import (
    Context,
    DeleteSelector,
    MemoryPatch,
    Modality,
    Scope,
    assemble_runtime,
)
from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.errors import ConflictError, NotFoundError, PermissionDeniedError
from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.vision_embedder import VisionEmbedder, VisionEmbedderProducer
from tests.unit.api.fixtures import security_for

pytestmark = pytest.mark.integration


class Vlm(LLM):
    calls = 0

    def plugin_type(self):
        return PluginType.LLM

    def health(self):
        return None

    def chat(self, messages, **options):
        type(self).calls += 1
        return json.dumps({"content": "A red table screenshot with OCR text: quantity 42."})


class Encoder(VisionEmbedder):
    def plugin_type(self):
        return PluginType.EMBEDDER

    def health(self):
        return None

    def space(self):
        return "fixture/v1"

    def dimension(self):
        return 2

    def image(self, data):
        return [1.0, 0.0]

    def text(self, text):
        return [1.0, 0.0]


@pytest.fixture(autouse=True)
def register_image_dependencies():
    # Register defaults outside temporary plugin registration scopes.
    from jiuwen_memory.api.memory_api_impl.assembly import _register_all

    _register_all()


def image_configuration(tmp_path, scope, engine="agent", schema=False):
    return {
        "globals": {
            "video_archive": False,
            "schema_enabled": schema,
            "graph_enabled": False,
            "layers_index_enabled": False,
            "image_ingest": {
                "local_media_roots": [{"scope": asdict(scope), "root": str(tmp_path)}]
            },
        },
        "kv_store": {
            "default": {"target": "media_revision", "params": {"delegate": "media"}},
            "media": {"target": "memory"},
        },
        "llm": {"image": {"target": "image_fixture"}},
        "vision_embedder": {"image": {"target": "image_fixture"}},
        "normalizer": {
            "default": {
                "target": "routing",
                "params": {
                    "routes": {"image": {"target": "image", "params": {"vlm_port": "image"}}}
                },
            }
        },
        "constructor": {
            "default": {
                "target": "image_revision",
                "params": {
                    "delegate": "text",
                    "embedder": "default",
                    "vision_embedder": "image",
                    "media_limits": {"allow_volatile": True},
                },
            },
            "text": {"target": "hybrid", "params": {"embedder": "default", "chunker": "default"}},
        },
        "engine": {
            "default": {
                "target": engine,
                "params": {
                    "ingestor": "default",
                    "index_builder": "default",
                    "retriever": "default",
                },
            }
        },
    }


@pytest.mark.parametrize("engine", ["agent", "in_memory", "cloud"])
@pytest.mark.parametrize("schema", [False, True])
def test_add_image_is_one_memory_and_same_digest_skips_model(tmp_path, engine, schema):
    scope = Scope(org="o", user="u")
    path = tmp_path / "table.png"
    Image.new("RGB", (16, 16), "red").save(path)
    Vlm.calls = 0
    config = image_configuration(tmp_path, scope, engine, schema)
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        runtime = assemble_runtime(config=config)
        try:
            api = runtime.api
            security = security_for(api, scope)
            (first,) = api.add(
                path.as_uri(),
                scope,
                Modality.IMAGE,
                security=security,
                user_metadata={"note": "keep"},
            )
            assert first.content.startswith("A red table")
            assert first.system_metadata["pipeline"] == "image"
            assert first.provenance
            assert (
                api.media_resources.image.original(
                    first.source_ref,
                    scope,
                    media_revision=first.system_metadata["media_revision"],
                    security=security,
                )
                == path.read_bytes()
            )
            found = api.search("quantity", Context(scope=scope), security=security)
            assert first.id in [hit.unit_id for hit in found.items]
            visual = api.search(
                "red table",
                Context(scope=scope, extensions={"image_recall": "visual"}),
                security=security,
            )
            assert first.id in [hit.unit_id for hit in visual.items]
            assert first.assets[0].startswith("/media/assets/")
            (again,) = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert again.id == first.id
            assert (
                again.system_metadata["media_revision"] == first.system_metadata["media_revision"]
            )
            assert Vlm.calls == 1
            api.update(
                first.id, scope, MemoryPatch(content="human edit with table OCR"), security=security
            )
            edited = api.get(first.id, scope, security=security)
            assert edited.content == "human edit with table OCR"
            (edited_retry,) = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert edited_retry.content == edited.content
            assert Vlm.calls == 1
            assert api.get(first.id, scope, security=security).content == edited.content
            Image.new("RGB", (16, 16), "blue").save(path)
            (changed,) = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert changed.id == first.id
            assert changed.user_metadata["note"] == "keep"
            assert (
                changed.system_metadata["media_revision"] != first.system_metadata["media_revision"]
            )
            assert Vlm.calls == 2
            from jiuwen_memory_entry.core.api_contract import invoke_api

            transported = invoke_api(
                api,
                "add",
                {"content": path.as_uri(), "source": "image", "scope": asdict(scope)},
                security,
            )
            assert transported[0]["id"] == changed.id
            assert "job_id" not in transported[0]
            assert "image_input" not in transported[0]
            assert Vlm.calls == 2
            with pytest.raises(ConflictError):
                api.media_resources.image.original(
                    first.source_ref,
                    scope,
                    media_revision=first.system_metadata["media_revision"],
                    security=security,
                )
            assert (
                api.media_resources.image.original(
                    changed.source_ref,
                    scope,
                    media_revision=changed.system_metadata["media_revision"],
                    security=security,
                )
                == path.read_bytes()
            )
            assert changed.id in api.delete(
                DeleteSelector(scope=scope, unit_ids=[changed.id]), security=security
            )
            with pytest.raises(ConflictError):
                api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert Vlm.calls == 2
        finally:
            runtime.close()


def test_cancel_drains_image_model_without_publication(tmp_path, monkeypatch):
    scope = Scope(org="o", user="u")
    path = tmp_path / "cancel.png"
    Image.new("RGB", (16, 16), "red").save(path)
    entered, release = Event(), Event()

    def slow_chat(self, messages, **options):
        entered.set()
        assert release.wait(5), "model worker was not released"
        return json.dumps({"content": "image result"})

    monkeypatch.setattr(Vlm, "chat", slow_chat)
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        runtime = assemble_runtime(config=image_configuration(tmp_path, scope))
        try:
            security = security_for(runtime.api, scope)

            async def scenario():
                task = asyncio.create_task(
                    runtime.api.add_async(
                        path.as_uri(),
                        scope,
                        Modality.IMAGE,
                        security=security,
                    )
                )
                assert await asyncio.to_thread(entered.wait, 3), "model was not reached"
                task.cancel()
                release.set()
                with pytest.raises(asyncio.CancelledError) as caught:
                    await task
                assert not caught.value.partial_write
                assert not caught.value.unit_ids

            asyncio.run(scenario())
            from jiuwen_memory.common.type_def.image_evidence import asset_identity

            with pytest.raises(NotFoundError):
                runtime.api.get(asset_identity(scope, path.as_uri()), scope, security=security)
        finally:
            release.set()
            runtime.close()


def test_original_read_checks_read_permission_before_fetching_media(tmp_path, monkeypatch):
    from jiuwen_memory.storage.media_revisions import MediaRevisionStore

    scope = Scope(org="o", user="u")
    path = tmp_path / "protected.png"
    Image.new("RGB", (16, 16), "red").save(path)
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        runtime = assemble_runtime(config=image_configuration(tmp_path, scope))
        try:
            api = runtime.api
            (unit,) = api.add(
                path.as_uri(), scope, Modality.IMAGE, security=security_for(api, scope)
            )
            calls = []
            original_read = MediaRevisionStore.read_blob

            def record_read(self, *args):
                calls.append(True)
                return original_read(self, *args)

            monkeypatch.setattr(MediaRevisionStore, "read_blob", record_read)
            with pytest.raises(PermissionDeniedError):
                api.media_resources.image.original(
                    unit.source_ref,
                    scope,
                    media_revision=unit.system_metadata["media_revision"],
                    security=security_for(api, Scope(org="o", user="other")),
                )
            assert not calls, "denied READ must not fetch a manifest or original chunk"
        finally:
            runtime.close()


def test_retry_after_vector_failure_reuses_validated_image_analysis(tmp_path, monkeypatch):
    scope = Scope(org="o", user="u")
    path = tmp_path / "retry.png"
    Image.new("RGB", (16, 16), "red").save(path)
    original_encoder = Encoder.image
    encoder_calls = []

    def failing_encoder(self, data):
        encoder_calls.append(True)
        if len(encoder_calls) == 1:
            raise TimeoutError("encoder timeout")
        return original_encoder(self, data)

    monkeypatch.setattr(Encoder, "image", failing_encoder)
    Vlm.calls = 0
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        runtime = assemble_runtime(config=image_configuration(tmp_path, scope))
        try:
            api = runtime.api
            security = security_for(api, scope)
            with pytest.raises(TimeoutError) as caught:
                api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert not caught.value.partial_write
            assert not caught.value.unit_ids
            (unit,) = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert unit.id
            assert Vlm.calls == 1, "validated model output must survive downstream retry"
            assert len(encoder_calls) == 2
        finally:
            runtime.close()


@pytest.mark.parametrize("batch", [False, True])
@pytest.mark.parametrize("denied", ["read", "update"])
def test_existing_image_authorization_precedes_model_and_publication(
    tmp_path, monkeypatch, batch, denied
):
    # White-box fault injection and assertions of internal state.
    # pylint: disable=protected-access,huawei-protected-access
    from jiuwen_memory.common.security.types import Action
    from jiuwen_memory.control.types import BatchWriteItem

    scope = Scope(org="o", user="u")
    path = tmp_path / "access.png"
    Image.new("RGB", (16, 16), "red").save(path)
    Vlm.calls = 0
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        runtime = assemble_runtime(config=image_configuration(tmp_path, scope))
        try:
            api = runtime.api
            security = security_for(api, scope)
            (first,) = api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            if denied == "update":
                Image.new("RGB", (16, 16), "blue").save(path)
            original_authorize = api._authorize
            observed = []

            def authorize(security, target, action, operation, *args, **kwargs):
                if action in {Action.READ, Action.UPDATE}:
                    observed.append(action)
                    context = kwargs["context"]
                    assert context.unit_id == first.id
                    assert context.metadata["author_principal"] == "user:u"
                    if action.value == denied:
                        raise PermissionDeniedError(operation)
                return original_authorize(security, target, action, operation, *args, **kwargs)

            monkeypatch.setattr(api, "_authorize", authorize)
            if batch:
                result = api.batch_add(
                    [BatchWriteItem(content=path.as_uri(), scope=scope, source=Modality.IMAGE)],
                    security=security,
                )
                assert not result.outcomes[0].units
                assert result.outcomes[0].error_type == "PermissionDeniedError"
            else:
                with pytest.raises(PermissionDeniedError):
                    api.add(path.as_uri(), scope, Modality.IMAGE, security=security)
            assert Action.READ in observed
            assert Vlm.calls == 1, "denied reuse/replacement must not invoke a model"
            monkeypatch.setattr(api, "_authorize", original_authorize)
            current = api.get(first.id, scope, security=security)
            assert (
                current.system_metadata["media_revision"] == first.system_metadata["media_revision"]
            )
        finally:
            runtime.close()


@pytest.mark.parametrize("engine", ["agent", "in_memory", "cloud"])
@pytest.mark.parametrize("document", [False, True])
def test_uploaded_image_uses_native_add_and_kv_preview(tmp_path, engine, document):
    import base64
    import io
    import uuid

    from jiuwen_memory_entry.portal.media_transport import dispatch_images

    scope = Scope(org="o", user="u")
    output = io.BytesIO()
    Image.new("RGB", (3200, 1800), "red").save(output, format="PNG")
    original = output.getvalue()
    Vlm.calls = 0
    with LlmProducer.registration_scope(), VisionEmbedderProducer.registration_scope():
        LlmProducer.register("image_fixture")(lambda _config: Vlm())
        VisionEmbedderProducer.register("image_fixture")(lambda _config: Encoder())
        config = image_configuration(tmp_path, scope, engine)
        if document:
            config["globals"].update(
                write_document=True, watch_document=False, vector_enabled=False
            )
            config["markdown_store"] = {
                "default": {"target": "local", "params": {"root": str(tmp_path)}}
            }
            config["shadow_index"] = {"default": {"target": "sqlite"}}
            config["constructor"]["text"] = {"target": "document"}
        runtime = assemble_runtime(config=config)
        try:
            api = runtime.api
            security = security_for(api, scope)
            upload_id = uuid.uuid4().hex
            request = {"path": f'/v1/portal-images/uploads/{upload_id}', "method": "PUT",
                       "content_base64": base64.b64encode(original).decode(),
                       "content_length": len(original)}
            result = dispatch_images(api, request, scope, security)
            unit = result["items"][0]
            assert len(result["items"]) == 1
            assert unit["system_metadata"]["pipeline"] == "image"
            revision = unit["system_metadata"]["media_revision"]
            listed = dispatch_images(
                api, {"path": "/v1/portal-images/memories", "method": "GET"}, scope, security
            )
            assert listed["count"] == 1
            assert listed["items"][0]["id"] == unit["id"]
            matching = dispatch_images(
                api,
                {"path": "/v1/portal-images/memories?text=quantity", "method": "GET"},
                scope,
                security,
            )
            assert matching["count"] == 1
            missing = dispatch_images(
                api,
                {"path": "/v1/portal-images/memories?text=absentword", "method": "GET"},
                scope,
                security,
            )
            assert missing["count"] == 0
            preview = dispatch_images(
                api,
                {"path": f"/v1/portal-images/preview/{unit['id']}/{revision}", "method": "GET"},
                scope,
                security,
            )
            data = base64.b64decode(preview["media_base64"])
            assert len(data) <= 512 * 1024
            with Image.open(io.BytesIO(data)) as image:
                assert max(image.size) <= 1600
            assert (
                api.media_resources.image.original(
                    unit["source_ref"], scope, media_revision=revision, security=security
                )
                == original
            )
            found = api.search("quantity", Context(scope=scope), security=security)
            assert unit["id"] in [hit.unit_id for hit in found.items]
            dispatch_images(api, request, scope, security)
            assert Vlm.calls == 1
            assert unit["id"] in api.delete(
                DeleteSelector(scope=scope, unit_ids=[unit["id"]]), security=security
            )
            assert (
                dispatch_images(
                    api, {"path": "/v1/portal-images/memories", "method": "GET"}, scope, security
                )["count"]
                == 0
            )
            with pytest.raises(PermissionDeniedError):
                dispatch_images(api, {"path": "/v1/portal-images/memories", "method": "GET"}, scope,
                                security_for(api, Scope(org="o", user="other")))
        finally:
            runtime.close()
