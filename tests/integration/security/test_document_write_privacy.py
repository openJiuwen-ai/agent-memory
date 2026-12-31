"""The protected document boundary covers disk, shadow, and existing human access."""

import asyncio
import json
import os
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from copy import deepcopy
from dataclasses import replace
from pathlib import Path
from threading import Barrier

import pytest

from jiuwen_memory.api import (
    BatchWriteItem,
    Context,
    DeleteMode,
    DeleteSelector,
    MemoryPatch,
    Modality,
    NotFoundError,
    PermissionDeniedError,
    Scope,
    SpaceSpec,
    UpdateMode,
    UpdateSelector,
    ValidationError,
    _prepare_document_dreaming,
    assemble_server_runtime,
)
from jiuwen_memory.api.collective import (
    COLLECTIVE_MANAGER_ID,
    Dimension,
    Member,
    bind_collective_context,
)
from jiuwen_memory.common.factory.factory import Factory
from jiuwen_memory.common.security import internal_context
from jiuwen_memory.common.security.types import Role
from jiuwen_memory.common.type_def import LifecycleState, MemoryUnit, Segment
from jiuwen_memory.construction.experience_consolidation import collect_skill_writes
from jiuwen_memory.construction.index_builder_impl.document_index_builder import (
    DocumentIndexBuilder,
)
from jiuwen_memory.construction.index_builder_impl.skill_file_output import SkillFileOutput
from jiuwen_memory.storage.markdown_impl._md_blocks import collect_md_blocks
from jiuwen_memory.storage.shadow_impl.sqlite_shadow_index import SqliteDocumentShadowIndex
from jiuwen_memory.storage.store_manager import StoreManager
from jiuwen_memory.storage.watchdog_impl.local_watchdog import LocalWatchdog
from tests.integration.portal.test_document_portal import document_config
from tests.integration.security.test_memory_privacy import INVITE, SCOPE, security
from tests.integration.security.test_memory_privacy import config as privacy_config
from tests.support.scoped_authenticator import ScopedAuthenticator
from tests.support.virtual_passkey import VirtualPasskey

pytestmark = pytest.mark.integration


def settings(tmp_path):
    values = document_config(tmp_path / "documents", watch=True)
    secure = privacy_config(tmp_path, human=True)
    for key in (
        "privacy", "privacy_store", "cryptography", "key_provider", "human_authenticator",
    ):
        values[key] = secure[key]
    values["globals"]["privacy_enabled"] = True
    return values


def _file(tmp_path, unit):
    return tmp_path / "documents" / unit.system_metadata["md_filename"]


@pytest.fixture
def protected_domain(tmp_path):
    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(config=settings(tmp_path))
    try:
        store = next(component for component in components if isinstance(component, StoreManager))
        yield runtime.api, store.domain_store()
    finally:
        runtime.close()


def test_document_add_edit_recall_and_human_view(tmp_path):
    runtime = assemble_server_runtime(config=settings(tmp_path))
    ctx = security()
    context = Context(scope=SCOPE)
    phone = "13800138000"
    new_phone = "13900139001"
    try:
        api = runtime.api
        old = api.add(
            f"联系：{phone}", SCOPE, security=ctx,
            system_metadata={"md_title": f"联系人 {phone}"},
        )[0]
        path = _file(tmp_path, old)
        original = path.read_text(encoding="utf-8")
        assert phone not in original and original.count("[JW-PRIVATE:") == 2
        assert api.read_md_file(context, path.name, security=ctx)[0].id == old.id
        current, = api.edit_md_file(
            context, path.name, old.content, f"联系：{new_phone}", security=ctx,
        )
        assert current.supersedes == old.id
        assert phone not in path.read_text(encoding="utf-8")
        assert new_phone not in path.read_text(encoding="utf-8")
        assert api.get(current.id, SCOPE, security=ctx).content == current.content
        matches = api.search("联系", context, security=ctx)
        assert new_phone not in str(matches)
        assert any(item.unit_id == current.id for item in matches.items)

        view, key = runtime.human_view, VirtualPasskey()
        begin = view.begin({"invite": INVITE}, "browser")
        assert view.finish({
            "challenge_id": begin["challenge_id"],
            "credential": key.response(begin, enroll=True),
        }, "browser") == {"enrolled": True}
        begin = view.begin({
            "scope": {"org": SCOPE.org, "user": SCOPE.user}, "unit_id": current.id,
        }, "browser", security=ctx)
        assert view.finish({
            **begin["target"], "challenge_id": begin["challenge_id"],
            "credential": key.response(begin, counter=2),
        }, "browser")["content"] == f"联系：{new_phone}"
    finally:
        runtime.close()


@pytest.mark.parametrize("old_text", ["foreign fact", "# foreign", "own fact\n\n# foreign"])
def test_protected_edit_checks_every_affected_owner(protected_domain, tmp_path, old_text):
    from jiuwen_memory.common.type_def import MD_TITLE_KEY

    _, domain = protected_domain
    for name, owner in (("own", SCOPE), ("foreign", replace(SCOPE, user="other"))):
        unit = MemoryUnit(
            id=name, scope=owner, segments=[Segment(content=f"{name} fact")],
            system_metadata={MD_TITLE_KEY: name},
        )
        domain.add(owner, [unit])
    path = _file(tmp_path, unit)
    before = path.read_bytes()
    with pytest.raises(PermissionDeniedError):
        domain.edit_md_file(SCOPE, "MEMORY.md", old_text, "replacement")
    assert path.read_bytes() == before


def test_protected_profile_edit_marks_superseded_version(protected_domain):
    api, domain = protected_domain
    ctx = security()
    context = Context(scope=SCOPE)
    old = MemoryUnit(
        id="profile-old", scope=SCOPE, segments=[Segment(content="用户住在杭州")],
        system_metadata={"memory_class": "user_profile"},
    )
    domain.add(SCOPE, [old])
    current, = api.edit_md_file(context, "USER.md", "杭州", "苏州", security=ctx)
    assert current.supersedes == old.id
    assert current.content == "用户住在苏州"
    assert api.read_md_file(context, "USER.md", security=ctx)[0].id == current.id
    previous = api.get(old.id, SCOPE, security=ctx)
    assert previous.system_metadata["md_edit_superseded"] is True


@pytest.mark.parametrize("special_first", [False, True])
@pytest.mark.parametrize("kind", ["experience", "video"])
def test_mixed_document_batch_rejected_before_publication(
    protected_domain, tmp_path, kind, special_first,
):
    _, domain = protected_domain
    text = MemoryUnit(
        id="plain", scope=SCOPE, segments=[Segment(content="contact 13800138000")],
        system_metadata={"project": "notes"},
    )
    special = MemoryUnit(
        id="special", scope=SCOPE, segments=[Segment(content="contact 13900139002")],
    )
    if kind == "experience":
        special.system_metadata.update(memory_type="experience", category="reports")
    else:
        special.segments[0].source = Modality.VIDEO
    units = [special, text] if special_first else [text, special]
    original = deepcopy(units)
    with pytest.raises(ValidationError, match="separate batches"):
        domain.add(SCOPE, units)
    assert units == original
    assert domain.get(SCOPE, [text.id, special.id]) == []
    assert not list((tmp_path / "documents").rglob("*.md"))

    for unit in units:
        domain.add(SCOPE, [unit])
    assert len(domain.get(SCOPE, [text.id, special.id])) == 2


def test_large_protected_document_batch_commits_or_rolls_back(protected_domain, monkeypatch):
    _, domain = protected_domain
    projects = ("project-a", "project-b")

    def batch():
        return [
            MemoryUnit(
                id=f"batch-{index}", scope=SCOPE,
                segments=[Segment(content=f"联系 {index}：13800138000")],
                system_metadata={"project": projects[index % 2]},
            )
            for index in range(65)
        ]

    original_replace = os.replace

    def fail_second_file(source, target, **options):
        if Path(target).parent.name == projects[1]:
            raise OSError("test second file publish error")
        return original_replace(source, target, **options)

    with monkeypatch.context() as patch:
        patch.setattr(os, "replace", fail_second_file)
        with pytest.raises(OSError, match="second file publish error"):
            domain.add(SCOPE, batch())

    for project in projects:
        assert domain.read_md_file(SCOPE, "MEMORY.md", project=project) == []

    domain.add(SCOPE, batch())
    for index, project in enumerate(projects):
        units = domain.read_md_file(SCOPE, "MEMORY.md", project=project)
        assert [unit.id for unit in units] == [f"batch-{i}" for i in range(index, 65, 2)]
        assert all("[JW-PRIVATE:" in unit.content for unit in units)


def test_team_documents_use_the_protected_snapshot(protected_domain, tmp_path):
    _, domain = protected_domain
    phone = "13800138000"
    unit = MemoryUnit(
        id="team-phone", scope=SCOPE, segments=[Segment(content=f"联系 {phone}")],
        system_metadata={"collective_destination": "team", "team": "team-a"},
    )
    domain.add(SCOPE, [unit])
    path = unit.system_metadata["md_filename"]
    assert phone not in _file(tmp_path, unit).read_text(encoding="utf-8")
    assert domain.read_md_file(SCOPE, "MEMORY.md", collective_path=path)[0].id == unit.id
    assert domain.read_md_file(
        replace(SCOPE, user="bob"), "MEMORY.md", collective_path=path,
    ) == []
    edited, = domain.edit_md_file(
        SCOPE, "MEMORY.md", "联系", "新联系", collective_path=path,
    )
    assert edited.supersedes == unit.id
    assert domain.read_md_file(SCOPE, "MEMORY.md", collective_path=path)[0].id == edited.id


def test_collective_api_protects_team_text_and_preserves_membership(tmp_path, monkeypatch):
    def extract(sources, _destinations):
        return [
            MemoryUnit(
                segments=[Segment(content=sources[0].content)],
                system_metadata={"collective_destination": "team"},
            )
        ]

    monkeypatch.setattr(
        "jiuwen_memory.api.memory_api_impl.assembly._bind_collective_extractor",
        lambda _ctx: extract,
    )
    runtime = assemble_server_runtime(config=settings(tmp_path))
    try:
        api = runtime.api
        member = replace(SCOPE, agent="main_agent")
        admin = internal_context(ScopedAuthenticator(
            replace(SCOPE, user=COLLECTIVE_MANAGER_ID), role=Role.ADMIN,
        ))
        team = Dimension(SCOPE.org, "", "team", "team-a")
        api.init_collective_dimension(team, [Member(member)], security=admin)
        actor = bind_collective_context(security(), {"team": team.id})
        units = api.add(
            "", member, security=actor,
            system_metadata={
                "infer": True,
                "sources": [{"id": "turn", "role": "user", "text": "team update 13800138000"}],
            },
        )
        unit, = units
        assert "[JW-PRIVATE:" in unit.content
        assert "13800138000" not in _file(tmp_path, unit).read_text(encoding="utf-8")
        context = Context(scope=member, extensions={"collective_target": "team"})
        assert api.read_md_file(context, "MEMORY.md", security=actor)[0].id == unit.id
        edited, = api.edit_md_file(context, "MEMORY.md", "team update", "team edit", security=actor)
        assert edited.supersedes == unit.id
    finally:
        runtime.close()


def test_dreaming_can_update_protected_blocks_and_publish_a_protected_summary(
    protected_domain, tmp_path,
):
    api, domain = protected_domain
    context = Context(scope=SCOPE)
    ctx = security()
    assert domain.supports_document_consolidation
    first, = api.add("first", SCOPE, security=ctx)
    second, = api.add("second", SCOPE, security=ctx)
    kept, retired = deepcopy(first), deepcopy(second)
    kept.segments[0].content = "combine 13800138000"
    retired.lifecycle = LifecycleState.ARCHIVED
    assert domain.commit_consolidation((first, second), (kept, retired))
    assert "13800138000" not in _file(tmp_path, first).read_text(encoding="utf-8")
    assert [item.id for item in api.read_md_file(context, "MEMORY.md", security=ctx)] == [first.id]
    profile = api.read_md_file(context, "user_profile.md", whole_document=True, security=ctx)
    api.edit_md_file(
        context, "user_profile.md", "", "电话：13900139001",
        revision=profile["revision"], security=ctx,
    )
    profile = api.read_md_file(context, "user_profile.md", whole_document=True, security=ctx)
    assert "13900139001" not in profile["body"] and "JW-PRIVATE" in profile["body"]


def test_protected_documents_allow_resident_consolidation_schedule(tmp_path):
    values = settings(tmp_path)
    values["globals"]["memory_consolidation"] = {"enabled": True}
    prepared, _, interval = _prepare_document_dreaming(values, resident=True)
    assert "dreaming_registry_store" in prepared["globals"]
    assert interval is not None


def test_watchdog_resanitizes_external_changes_before_indexing_after_restart(tmp_path):
    values = settings(tmp_path)
    ctx = security()
    context = Context(scope=SCOPE)
    runtime = assemble_server_runtime(config=values)
    try:
        stored = runtime.api.add("可信记忆 13800138000", SCOPE, security=ctx)[0]
        path = _file(tmp_path, stored)
    finally:
        runtime.close()

    outside = "outside-change 13900139001"
    path.write_text(f"# External\n{outside}\n\n", encoding="utf-8")
    watchdogs = []

    def observe(instance):
        if isinstance(instance, LocalWatchdog):
            watchdogs.append(instance)

    with Factory.observe_builds(observe):
        runtime = assemble_server_runtime(config=values)
    try:
        assert len(watchdogs) == 1
        raw = path.parent / "ordinary" / "MEMORY.md"
        raw.parent.mkdir()
        raw.write_text("# Ordinary\nordinary text 13900139002\n\n", encoding="utf-8")
        # 仅有可信快照的文档变更了记忆索引，无主文件只脱敏并隔离。
        assert watchdogs[0].reconcile_all() == 1
        assert "13900139002" not in raw.read_text(encoding="utf-8")
        assert "13900139001" not in path.read_text(encoding="utf-8")
        assert watchdogs[0].reconcile_all() == 0
        api = runtime.api
        updated, = api.read_md_file(context, path.name, security=ctx)
        assert "outside-change" in updated.content and "13900139001" not in updated.content
        assert outside not in str(api.search("outside-change", context, security=ctx))
        api.edit_md_file(context, path.name, updated.content, "another edit", security=ctx)
        api.add("新记忆", SCOPE, security=ctx)
    finally:
        runtime.close()


@pytest.mark.parametrize("with_video", [False, True])
def test_existing_document_is_protected_on_the_next_controlled_write(tmp_path, with_video):
    previous = document_config(tmp_path / "documents")
    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(config=previous)
    try:
        old, = runtime.api.add("旧数据：13800138000", SCOPE, security=security())
        path = _file(tmp_path, old)
        if with_video:
            store = next(c for c in components if isinstance(c, StoreManager))
            store.domain_store().add(SCOPE, [
                MemoryUnit(
                    id="old-video", scope=SCOPE,
                    segments=[Segment(content="video phone 13900139002", source=Modality.VIDEO)],
                )
            ])
            assert "13900139002" in path.read_text(encoding="utf-8")
    finally:
        runtime.close()

    runtime = assemble_server_runtime(
        config=settings(tmp_path), agent_read_policy=lambda *_: frozenset({"S2"}),
    )
    try:
        api = runtime.api
        assert "13800138000" in api.get(old.id, SCOPE, security=security()).content
        unit, = api.add("新增数据：13900139001", SCOPE, security=security())
        text = path.read_text(encoding="utf-8")
        assert "13800138000" not in text and "13900139001" not in text
        assert unit.system_metadata["privacy_revision"]
        assert api.get(old.id, SCOPE, security=security()).system_metadata["privacy_revision"]
        if with_video:
            video = api.get("old-video", SCOPE, security=security())
            assert video.system_metadata["md_filename"] == "memory/VIDEO.md"
            assert "13900139002" not in _file(tmp_path, video).read_text(encoding="utf-8")
            assert "13900139002" not in text
            restored = api.read_agent_original(
                video.id, SCOPE, revision=video.system_metadata["privacy_revision"],
                security=security(), levels=frozenset({"S2"}),
            )
            assert "13900139002" in restored
    finally:
        runtime.close()


@pytest.mark.parametrize("mode", [UpdateMode.SUPERSEDE, UpdateMode.OVERWRITE])
def test_protected_update_and_purge_keep_the_document_in_sync(protected_domain, tmp_path, mode):
    api, _ = protected_domain
    ctx = security()
    old, = api.add("old phone 13800138000", SCOPE, security=ctx)
    unit = api.update(
        old.id, SCOPE, MemoryPatch(content="new phone 13900139001", mode=mode), security=ctx,
    )
    assert (unit.id == old.id) == (mode == UpdateMode.OVERWRITE)
    document = _file(tmp_path, old)
    assert "13900139001" not in document.read_text(encoding="utf-8")
    assert api.read_md_file(Context(scope=SCOPE), document.name, security=ctx)[0].id == unit.id
    api.delete(
        DeleteSelector(scope=SCOPE, unit_ids=[unit.id], mode=DeleteMode.PURGE), security=ctx,
    )
    assert document.read_text(encoding="utf-8") == ""
    with pytest.raises(NotFoundError):
        api.get(unit.id, SCOPE, security=ctx)


def test_delete_space_removes_only_its_protected_blocks(protected_domain, tmp_path):
    api, domain = protected_domain
    root = internal_context(ScopedAuthenticator(SCOPE, role=Role.ROOT))
    scope = replace(SCOPE, space="remove-space")
    api.create_space(SpaceSpec(org=scope.org, space=scope.space), security=root)
    target = MemoryUnit(
        id="doomed", scope=scope, segments=[Segment(content="remove phone 13800138000")],
    )
    other = MemoryUnit(
        id="kept", scope=SCOPE, segments=[Segment(content="keep phone 13900139001")],
    )
    domain.add(scope, [target])
    domain.add(SCOPE, [other])
    api.delete_space(scope.org, scope.space, security=root)
    assert domain.get(scope, [target.id]) == []
    assert domain.get(SCOPE, [other.id])[0].content == other.content
    assert _file(tmp_path, other).read_text(encoding="utf-8").count("[JW-PRIVATE:") == 1


def test_text_ingest_protects_the_generated_memory(protected_domain, tmp_path):
    api, _ = protected_domain
    ctx = security()
    job = api.submit_ingest(
        "background phone 13800138000", SCOPE, Modality.TEXT, security=ctx,
        payload_id="test-job", source_ref="test",
    )
    deadline = time.monotonic() + 10
    while True:
        status = api.job_status(job.job.id, scope=SCOPE, security=ctx)
        if status.status.value not in {"pending", "running"} or time.monotonic() >= deadline:
            break
        time.sleep(0.02)
    assert status.status.value == "succeeded", status.detail
    unit = api.get(status.detail["unit_ids"], SCOPE, security=ctx)
    assert "13800138000" not in _file(tmp_path, unit).read_text(encoding="utf-8")


def test_experience_and_portable_skill_mask_sensitive_text(protected_domain, tmp_path):
    api, domain = protected_domain
    text, = api.add("protected phone 13800138000", SCOPE, security=security())
    experience = MemoryUnit(
        scope=SCOPE, segments=[Segment(content="experience phone 13900139002")],
        system_metadata={"memory_type": "experience", "category": "reports"},
    )
    domain.add(SCOPE, [experience])
    assert "13800138000" not in _file(tmp_path, text).read_text(encoding="utf-8")
    assert "13900139002" not in _file(tmp_path, experience).read_text(encoding="utf-8")

    skill = MemoryUnit(
        scope=SCOPE, tags=["approved"], segments=[Segment(content="skill phone 13900139003")],
        system_metadata={"memory_type": "skill", "skill_name": "sample-skill"},
    )
    builder = DocumentIndexBuilder(domain, skill_files=SkillFileOutput(str(tmp_path)))
    counts = {}
    with collect_skill_writes(counts):
        builder.build([skill])
        builder.build([skill])
    assert counts == {"skills_created": 1}, "隐私写入只统计首次保存成功的技能"
    assert "13900139003" not in (
        tmp_path / "distilled" / "sample-skill" / "SKILL.md"
    ).read_text(encoding="utf-8")


def test_batch_update_and_batch_add_use_protected_commits(protected_domain):
    api, _ = protected_domain
    ctx = security()
    batch = api.batch_add(
        [BatchWriteItem(content=f"old {i} 13800138000") for i in range(2)], SCOPE, security=ctx,
    )
    ids = [outcome.units[0].id for outcome in batch.outcomes]
    result = api.batch_update(
        UpdateSelector(scope=SCOPE, unit_ids=ids),
        [MemoryPatch(content=f"new {i} 13900139001") for i in range(2)], security=ctx,
    )
    assert len(result.outcomes) == 2
    assert all(outcome.updated_unit is not None for outcome in result.outcomes), result
    current = api.read_md_file(Context(scope=SCOPE), "MEMORY.md", security=ctx)
    assert len(current) == 2
    assert all("13900139001" not in unit.content for unit in current)


def test_markdown_publish_failure_keeps_previous_shadow_and_document(tmp_path, monkeypatch):
    values = settings(tmp_path)
    runtime = assemble_server_runtime(config=values)
    ctx = security()
    context = Context(scope=SCOPE)
    try:
        api = runtime.api
        old = api.add("旧号码 13800138000", SCOPE, security=ctx)[0]
        path = _file(tmp_path, old)
        before = path.read_bytes()
        original_replace = os.replace

        def reject(source, target, **options):
            if Path(target) == path:
                assert b"13900139001" not in Path(source).read_bytes()
                raise OSError("test publish error")
            return original_replace(source, target, **options)

        with monkeypatch.context() as patch:
            patch.setattr(os, "replace", reject)
            with pytest.raises(OSError, match="publish error"):
                api.edit_md_file(
                    context, path.name, old.content, "新号码 13900139001", security=ctx,
                )
        assert path.read_bytes() == before
        assert not any(path.parent.glob(".privacy-*"))
        assert api.read_md_file(context, path.name, security=ctx)[0].id == old.id
        assert api.get(old.id, SCOPE, security=ctx).system_metadata["privacy_revision"] == (
            old.system_metadata["privacy_revision"]
        )
        current, = api.edit_md_file(
            context, path.name, old.content, "新号码 13900139001", security=ctx,
        )
        assert current.supersedes == old.id
        assert "13900139001" not in path.read_text(encoding="utf-8")
        assert not any(path.parent.glob(".privacy-*"))
        if os.name == "posix":
            assert path.stat().st_mode & 0o077 == 0
    finally:
        runtime.close()


def test_shadow_failure_after_markdown_publish_restores_previous_version(tmp_path, monkeypatch):
    runtime = assemble_server_runtime(config=settings(tmp_path))
    ctx = security()
    context = Context(scope=SCOPE)
    try:
        api = runtime.api
        old, = api.add("工单联系：13800138000", SCOPE, security=ctx)
        path = _file(tmp_path, old)
        before = path.read_bytes()
        commit = SqliteDocumentShadowIndex.commit_protected_documents

        def fail_after_publish(self, changes, inserted, superseded, publish):
            @contextmanager
            def reject_commit():
                with publish():
                    assert path.read_bytes() != before
                    assert b"13900139001" not in path.read_bytes()
                    raise OSError("test shadow commit error")

            return commit(self, changes, inserted, superseded, reject_commit)

        with monkeypatch.context() as patch:
            patch.setattr(
                SqliteDocumentShadowIndex, "commit_protected_documents", fail_after_publish,
            )
            with pytest.raises(OSError, match="shadow commit error"):
                api.edit_md_file(
                    context, path.name, old.content, "工单联系：13900139001", security=ctx,
                )
        assert path.read_bytes() == before
        assert [unit.id for unit in api.read_md_file(context, path.name, security=ctx)] == [old.id]
        current, = api.edit_md_file(
            context, path.name, old.content, "工单联系：13900139001", security=ctx,
        )
        assert current.supersedes == old.id
    finally:
        runtime.close()


def test_concurrent_edit_checks_entire_affected_block(tmp_path):
    runtime = assemble_server_runtime(config=settings(tmp_path))
    ctx = security()
    context = Context(scope=SCOPE)
    try:
        api = runtime.api
        old, = api.add("联系电话：13800138待补", SCOPE, security=ctx)
        path = _file(tmp_path, old)
        simultaneous = Barrier(2, timeout=5)

        def edit(suffix):
            simultaneous.wait()
            try:
                return api.edit_md_file(context, path.name, "待补", suffix, security=ctx)[0]
            except NotFoundError:
                return None

        with ThreadPoolExecutor(max_workers=2) as pool:
            committed, = [result for result in pool.map(edit, ["000", "001"]) if result]
        assert committed.supersedes == old.id
        assert committed.content.startswith("联系电话：[JW-PRIVATE:")
        disk = path.read_text(encoding="utf-8")
        assert "13800138" not in disk and "待补" not in disk
        assert [unit.id for unit in api.read_md_file(context, path.name, security=ctx)] == [
            committed.id,
        ]
    finally:
        runtime.close()


def test_granted_fragments_are_bound_to_actor_level_and_current_version(tmp_path):
    from tests.integration.security.test_memory_privacy import TEXT

    grant = frozenset({"S2", "S3"})
    runtime = assemble_server_runtime(
        config=settings(tmp_path),
        agent_read_policy=lambda sec, scope: (
            grant if sec.auth.actor == scope == SCOPE else frozenset()
        ),
    )
    api = runtime.api
    ctx = security()
    try:
        unit, = api.add(TEXT, SCOPE, security=ctx)
        revision = unit.system_metadata["privacy_revision"]

        def reveal(*levels, sec=ctx, version=revision):
            return api.read_agent_original(
                unit.id, SCOPE, revision=version, security=sec, levels=frozenset(levels),
            )

        assert reveal("S2", "S3") == TEXT
        assert "13800138000" in reveal("S2") and "private-demo-value" not in reveal("S2")
        assert "13800138000" not in reveal("S3") and "private-demo-value" in reveal("S3")
        assert api.get(unit.id, SCOPE, security=ctx).content == unit.content
        with pytest.raises(PermissionDeniedError):
            reveal("S3", version="a" * 32)
        with pytest.raises(PermissionDeniedError):
            reveal("S2", sec=security(replace(SCOPE, user="other")))
        with pytest.raises(PermissionDeniedError):
            reveal("S2", "S1")
        grant = frozenset()
        with pytest.raises(PermissionDeniedError):
            reveal("S3")
    finally:
        runtime.close()


def test_whole_summary_grant_uses_current_body_and_scope(tmp_path):
    runtime = assemble_server_runtime(
        config=settings(tmp_path), agent_read_policy=lambda *_: frozenset({"S2"}),
    )
    api, context, ctx = runtime.api, Context(scope=SCOPE), security()
    try:
        name = "user_profile.md"
        current = api.read_md_file(context, name, whole_document=True, security=ctx)
        api.edit_md_file(
            context, name, "", "电话 13800138000", revision=current["revision"], security=ctx,
        )
        updated = api.read_md_file(context, name, whole_document=True, security=ctx)
        assert "13800138000" not in updated["body"]
        args = {"security": ctx, "levels": frozenset({"S2"})}
        original = api.read_agent_summary(context, name, revision=updated["revision"], **args)
        assert "13800138000" in original
        with pytest.raises(PermissionDeniedError):
            api.read_agent_summary(context, name, revision=current["revision"], **args)
    finally:
        runtime.close()


def test_live_watchdog_redacts_saved_text_and_preserves_agent_access(tmp_path):
    pytest.importorskip("watchdog")
    asyncio.run(_check_live_watchdog(tmp_path))


async def _check_live_watchdog(tmp_path):
    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(
            config=settings(tmp_path), agent_read_policy=lambda *_: frozenset({"S2"}),
        )
    watcher = next(obj for obj in components if isinstance(obj, LocalWatchdog))
    api, ctx = runtime.api, security()
    try:
        unit, = await asyncio.to_thread(api.add, "before", SCOPE, security=ctx)
        path = _file(tmp_path, unit)
        watcher.start()
        async with asyncio.timeout(15):
            while not watcher.watcher_initialized:
                await asyncio.sleep(0.1)
            path.write_text("# Edited\nnew 13800138000\n\n", encoding="utf-8")
            while "[JW-PRIVATE:" not in path.read_text(encoding="utf-8"):
                await asyncio.sleep(0.1)
        updated, = await asyncio.to_thread(
            api.read_md_file, Context(scope=SCOPE), path.name, security=ctx,
        )
        assert "13800138000" not in updated.content
        original = await asyncio.to_thread(
            api.read_agent_original, updated.id, SCOPE,
            revision=updated.system_metadata["privacy_revision"],
            security=ctx, levels=frozenset({"S2"}),
        )
        assert "new 13800138000" in original
    finally:
        watcher.stop()
        runtime.close()


def test_skill_and_dreaming_summary_round_trip(tmp_path):
    import hashlib
    from unittest.mock import Mock

    from jiuwen_memory.construction.evolver_impl.long_term_memory_summary import (
        LongTermMemorySummary,
    )
    from jiuwen_memory.storage.security import StorageAccessContext

    components = []
    config = settings(tmp_path)
    root = tmp_path / "skills"
    config["constructor"]["experience"] = {
        "target": "document", "params": {"skill_files": {"root": str(root)}},
    }
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(
            config=config, agent_read_policy=lambda *_: frozenset({"S2"}),
        )
    try:
        api = runtime.api
        store = next(c for c in components if isinstance(c, StoreManager))
        domain = store.domain_store()
        args = {"security": security(), "levels": frozenset({"S2"})}
        skill = MemoryUnit(
            scope=SCOPE, tags=["approved"], segments=[Segment(content="Call 13900139002")],
            system_metadata={"memory_type": "skill", "skill_name": "sample-skill"},
        )
        DocumentIndexBuilder(domain, skill_files=SkillFileOutput(str(root))).build([skill])
        path = root / "distilled" / "sample-skill" / "SKILL.md"
        text = path.read_text(encoding="utf-8")
        assert "13900139002" not in text and "[JW-PRIVATE:" in text
        digest = hashlib.sha256(text.encode()).hexdigest()
        assert "13900139002" in api.read_agent_skill("sample-skill", SCOPE, revision=digest, **args)
        path.write_text("changed", encoding="utf-8")
        with pytest.raises(PermissionDeniedError):
            api.read_agent_skill("sample-skill", SCOPE, revision=digest, **args)
        api.add("联系电话 13800138000", SCOPE, security=security())

        def summarize(messages, *, max_tokens):
            payload = json.loads(messages[-1].content)
            contact, = payload["memories"]
            assert "[JW-PRIVATE:" in contact and "13800138000" not in contact
            return f"长期联系方式为{contact}。"

        model = Mock()
        model.chat.side_effect = summarize
        summary = LongTermMemorySummary(domain, lambda: model)
        assert summary.summarize_documents(
            SCOPE, [SCOPE], None, lambda _: True, lambda _: True, lambda: None,
            StorageAccessContext(actor=SCOPE), authorize_publish=lambda: None,
        ) == ["memory/memory_summary.md"]
        assert "13800138000" not in str(model.chat.call_args)
        context = Context(scope=SCOPE)
        masked = api.read_md_file(
            context, "memory_summary.md", whole_document=True, security=security(),
        )
        assert "13800138000" not in masked["body"] and "[JW-PRIVATE:" in masked["body"]
        restored = api.read_agent_summary(
            context, "memory_summary.md", revision=masked["revision"], **args,
        )
        assert "13800138000" in restored
    finally:
        runtime.close()


def test_watchdog_append_rejects_foreign_tokens_and_tracks_removed_blocks(tmp_path):
    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(
            config=settings(tmp_path), agent_read_policy=lambda *_: frozenset({"S2"}),
        )
    watcher = next(obj for obj in components if isinstance(obj, LocalWatchdog))
    api, ctx, context = runtime.api, security(), Context(scope=SCOPE)
    try:
        first, = api.add("13800138000", SCOPE, security=ctx)
        path = _file(tmp_path, first)
        source = path.read_text(encoding="utf-8")
        path.write_text(source + f"# Note\n{first.content} new 13900139002\n", encoding="utf-8")
        assert watcher.reconcile_all() == 1
        assert "13900139002" not in path.read_text(encoding="utf-8")
        rows = api.read_md_file(context, path.name, security=ctx)
        assert len(rows) == 2
        added = next(row for row in rows if row.id != first.id)
        text = api.read_agent_original(
            added.id, SCOPE, revision=added.system_metadata["privacy_revision"],
            security=ctx, levels=frozenset({"S2"}),
        )
        assert "13800138000" not in text and "13900139002" in text
        path.unlink()
        assert watcher.reconcile_all() == 1
        assert not path.exists()
        assert not api.read_md_file(context, path.name, security=ctx)
        assert watcher.reconcile_all() == 0
        api.add("new 13900139001", SCOPE, security=ctx)
        assert "13900139001" not in path.read_text(encoding="utf-8")
    finally:
        runtime.close()


def test_experience_external_edit_preserves_owner_and_sanitizes_sidecar(tmp_path):
    target = Scope(org="o", space="shared-experience")
    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(
            config=settings(tmp_path), agent_read_policy=lambda *_: frozenset({"S2"}),
        )
    watcher = next(obj for obj in components if isinstance(obj, LocalWatchdog))
    domain = next(c for c in components if isinstance(c, StoreManager)).domain_store()
    try:
        unit = MemoryUnit(
            scope=target, segments=[Segment(content="Call 13800138000")],
            system_metadata={"memory_type": "experience", "category": "reports"},
        )
        domain.add(target, [unit])
        path = _file(tmp_path, unit)
        path.write_text("- Call 13900139002\n\n", encoding="utf-8")
        watcher.reconcile_all()
        assert "13900139002" not in path.read_text(encoding="utf-8")
        meta = path.with_name(".EXPERIENCE.meta.json")
        assert "13900139002" not in meta.read_text(encoding="utf-8")
        authorized = internal_context(ScopedAuthenticator(SCOPE, role=Role.ROOT))
        current = runtime.api.get(unit.id, target, security=authorized)
        args = {
            "revision": current.system_metadata["privacy_revision"], "levels": frozenset({"S2"}),
        }
        with pytest.raises(PermissionDeniedError):
            runtime.api.read_agent_original(unit.id, target, security=security(), **args)
        original = runtime.api.read_agent_original(unit.id, target, security=authorized, **args)
        assert original == "Call 13900139002"
    finally:
        runtime.close()


@pytest.mark.parametrize("mode", ["unowned", "mixed", "recovery"])
def test_unowned_legacy_block_is_masked_without_adoption(tmp_path, mode):
    root = tmp_path / "documents"
    path = root / "memory" / "MEMORY.md"
    path.parent.mkdir(parents=True)
    source = ""
    expected = []
    if mode != "unowned":
        runtime = assemble_server_runtime(config=document_config(root))
        try:
            owned, = runtime.api.add("current", SCOPE, security=security())
            expected.append(owned.id)
            source = path.read_text("utf-8")
        finally:
            runtime.close()
    path.write_text("# old\nlegacy 13900139002\n\n" + source, "utf-8")

    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(config=settings(tmp_path))
    try:
        wd = next(obj for obj in components if isinstance(obj, LocalWatchdog))
        shadow = next(obj for obj in components if isinstance(obj, SqliteDocumentShadowIndex))
        name = path.relative_to(root).as_posix()
        if mode == "recovery":
            # Registration failed before the first authenticated write. No hash is known yet.
            shadow.set_pending_watchdog_paths({name})
        else:
            legacy = MemoryUnit(
                id="legacy", scope=Scope(), segments=[Segment(content="legacy 13900139002")],
                provenance=["watchdog_sync"], system_metadata={"md_filename": name},
            )
            shadow.insert_units(Scope(), [legacy])
        assert wd.reconcile_all() == 0
        assert "13900139002" not in path.read_text("utf-8")
        assert shadow.protected_document(name) is None
        masked_hash = collect_md_blocks(str(path))[0][0]
        assert shadow.unowned_hashes_by_md(SCOPE, name) == {masked_hash}
        assert [uid for uid, _ in shadow.list_units_by_md(SCOPE, name)] == expected
        # Only the title changes. The body is already known to the quarantine table.
        body = path.read_text("utf-8").partition("\n")[2]
        path.write_text("# Call 13900139002\n" + body, "utf-8")
        assert wd.reconcile_all() == 0
        assert "13900139002" not in path.read_text("utf-8"), "known hash skipped title masking"
        assert shadow.unowned_hashes_by_md(SCOPE, name) == {masked_hash}
        assert wd.reconcile_all() == 0
        with pytest.raises(ValidationError, match="Legacy Markdown blocks do not match"):
            runtime.api.add("another", SCOPE, security=security())
    finally:
        runtime.close()


def test_watchdog_recovers_verified_legacy_owner_on_first_external_edit(tmp_path):
    runtime = assemble_server_runtime(config=document_config(tmp_path / "documents"))
    try:
        unit, = runtime.api.add("old phone 13800138000", SCOPE, security=security())
        path = _file(tmp_path, unit)
    finally:
        runtime.close()
    path.write_text("# Edited\nnew 13900139002\n\n# Extra\nsupport 13900139003\n\n", "utf-8")
    components = []
    with Factory.observe_builds(components.append):
        runtime = assemble_server_runtime(
            config=settings(tmp_path), agent_read_policy=lambda *_: frozenset({"S2"}),
        )
    try:
        watcher = next(obj for obj in components if isinstance(obj, LocalWatchdog))
        assert watcher.reconcile_all() == 1
        assert watcher.reconcile_all() == 0
        assert "139001" not in path.read_text("utf-8")
        rows = runtime.api.read_md_file(Context(scope=SCOPE), path.name, security=security())
        assert len(rows) == 2
        for row, number in zip(rows, ("13900139002", "13900139003"), strict=True):
            assert number not in row.content
            assert number in runtime.api.read_agent_original(
                row.id, SCOPE, revision=row.system_metadata["privacy_revision"],
                security=security(), levels=frozenset({"S2"}),
            )
    finally:
        runtime.close()


def test_first_overwrite_of_legacy_document_survives_restart(tmp_path):
    runtime = assemble_server_runtime(config=document_config(tmp_path / "documents"))
    try:
        unit, = runtime.api.add("old phone 13800138000", SCOPE, security=security())
    finally:
        runtime.close()
    config = settings(tmp_path)
    runtime = assemble_server_runtime(config=config)
    try:
        runtime.api.update(
            unit.id, SCOPE, MemoryPatch(content="new 13900139002", mode=UpdateMode.OVERWRITE),
            security=security(),
        )
    finally:
        runtime.close()
    runtime = assemble_server_runtime(config=config)
    try:
        updated = runtime.api.get(unit.id, SCOPE, security=security())
        assert "new" in updated.content and "13900139002" not in updated.content
        assert "13900139002" not in _file(tmp_path, updated).read_text(encoding="utf-8")
    finally:
        runtime.close()


def test_original_access_requires_both_authentication_and_host_binding(protected_domain):
    from jiuwen_memory.common.errors import AuthenticationError

    api, _ = protected_domain
    unit, = api.add("密码：SyntheticDemoOnly_402", SCOPE, security=security())
    args = {
        "revision": unit.system_metadata["privacy_revision"], "levels": frozenset({"S3"}),
    }
    with pytest.raises(AuthenticationError):
        api.read_agent_original(unit.id, SCOPE, security=None, **args)
    with pytest.raises(PermissionDeniedError):
        api.read_agent_original(unit.id, SCOPE, security=security(), **args)
    assert "SyntheticDemoOnly_402" not in api.get(unit.id, SCOPE, security=security()).content
