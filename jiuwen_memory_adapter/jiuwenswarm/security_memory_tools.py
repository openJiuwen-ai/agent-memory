"""Native Swarm memory operations. Binding owns the Rail, the provider owns storage."""

import asyncio
import json
from uuid import uuid4

from ..agent_security.detectors.regex import CREDENTIAL_REF
from ..agent_security.hooks import Hook
from ..agent_security.runtime import Operation, SecurityDenied, encode_payload

MEMORY_TARGET = "memory:jiuwen"
READS = {
    "agent_memory_profile": "profile",
    "agent_memory_experience": "experience",
    "agent_memory_read_md_file": "document",
    "agent_memory_coding_memory_read": "document",
    "agent_memory_search": "search",
    "agent_memory_coding_memory_search": "search",
    "team_memory_search": "hits",
    "team_memory_read": "units",
}
# Only text values may change during approval. Never rewrite a document selector,
# the text being matched, a job id, a URI or a collective target.
ACTIONS = {
    "agent_memory_conclude": {"conclusion", "tags"},
    "agent_memory_edit_md_file": {"new_text"},
    "agent_memory_coding_memory_write": {"content"},
    "agent_memory_coding_memory_edit": {"new_text"},
    "agent_memory_video_submit": set(),
    "agent_memory_image_submit": set(),
    "agent_memory_audio_submit": set(),
    "agent_memory_video_status": set(),
    "team_memory_write": {"content"},
    "team_memory_edit": {"new_text"},
}
NATIVE_TOOLS = READS.keys() | ACTIONS.keys()


def credential_notice(views):
    # Only the SDK reader may emit an alias. Stored lookalikes are removed before projection.
    if any(CREDENTIAL_REF.search(view.content) for view in views):
        return "以下凭据引用可直接作为工具参数使用，执行时由系统自动替换。"
    return ""


class ReadToolProjection:
    """Keep approved read candidates separate from the public tool history for one turn."""

    def __init__(self, authorize):
        self._authorize = authorize
        self._views = {}

    def allowed(self):
        return self._authorize is not None and self._authorize()

    def clear(self):
        self._views.clear()

    def record(self, actor, call_id, name, views, masked_content):
        kind = READS[name]
        field = "blocks" if kind == "document" else "results"
        if name.startswith("team_memory_"):
            field = kind

        def result(content, notice=""):
            return encode_payload({
                **({"notice": notice} if notice else {}),
                "success": True, "count": len(views),
                field: [{"content": content(view)} for view in views],
            })

        public = result(masked_content)
        candidate = result(lambda view: view.content, credential_notice(views))
        if candidate != public:
            key = (actor, call_id)
            if not call_id or key in self._views or len(self._views) >= 64:
                raise SecurityDenied("记忆读取调用无法唯一关联")
            self._views[key] = (name, public, candidate)
        return public

    def apply(self, actor, messages):
        # Only the final transport's private copy may contain a granted original.
        # Never accept a marker embedded in a prompt, a different call or a later turn.
        if not self._views:
            return
        names, results = {}, {}
        for message in messages:
            if message["role"] == "assistant":
                for call in message.get("tool_calls") or ():
                    key = (actor, call["id"])
                    if key in self._views:
                        if key in names:
                            raise SecurityDenied("记忆读取调用标识重复")
                        names[key] = call["function"]["name"]
            elif message["role"] == "tool":
                key = (actor, message.get("tool_call_id"))
                if key in self._views:
                    if key in results or key not in names:
                        raise SecurityDenied("记忆读取结果无法唯一关联")
                    results[key] = message
        for key, message in results.items():
            name, public, candidate = self._views[key]
            if names[key] == name and message.get("content") == public:
                if not self.allowed():
                    raise SecurityDenied("记忆原文读取授权已改变")
                message["content"] = candidate


def check_arguments(provider, name, args):
    schema = next((s for s in provider.get_tool_schemas() if s["name"] == name), None)
    if schema is None:
        raise SecurityDenied("原生记忆能力未启用")
    params = schema["parameters"]
    fields = params["properties"]
    if args.keys() - fields.keys() or not set(params.get("required", ())) <= args.keys():
        raise SecurityDenied("原生记忆参数与工具定义不匹配")
    for key, value in args.items():
        spec = fields[key]
        if "enum" in spec and value not in spec["enum"]:
            raise SecurityDenied("记忆目标未获授权")
        if spec["type"] == "string" and not isinstance(value, str):
            raise SecurityDenied("记忆参数不是文本")
        if spec["type"] == "integer" and type(value) is not int:
            raise SecurityDenied("记忆参数不是整数")
        if spec["type"] == "array" and (
            not isinstance(value, list) or not all(isinstance(v, str) for v in value)
        ):
            raise SecurityDenied("记忆标签无效")


def receipt(name, result):
    # An edit can return full replacement units. Never pass those or exception
    # details into a second, untracked read channel.
    if result.get("success") is False:
        return encode_payload({"success": False, "error": "Memory operation failed"})
    fields = {"success", "count", "written", "status"}
    if name.startswith(("agent_memory_video_", "agent_memory_image_", "agent_memory_audio_")):
        fields.update((
            "job_id", "unit_ids", "reused", "partial_write", "retry_requires_reconciliation",
        ))
    return encode_payload({key: value for key, value in result.items() if key in fields})


async def execute_action(plugin, run, name, args, resolve):
    """Freeze arguments and rebind the authenticated provider at the last possible moment."""
    actor = run.actor
    provider, project, principal = resolve()
    check_arguments(provider, name, args)
    if (name in {"agent_memory_video_submit", "agent_memory_image_submit",
                 "agent_memory_audio_submit"}
            and not args["uri"].startswith("file:///")):
        raise SecurityDenied("媒体提交仅支持后端授权的本地文件")
    fixed = {k: v for k, v in args.items() if k not in ACTIONS[name]}
    body = {k: v for k, v in args.items() if k in ACTIONS[name]}
    guard = plugin.execution.guard
    revision = guard.revision
    snapshot = plugin.sources.snapshot(actor)
    operation = Operation.create(
        actor=actor, operation_id=uuid4().hex, hook=Hook.BEFORE_TOOL_CALL,
        target=MEMORY_TARGET, action=name, payload={"body": body, "selector": fixed},
        source_level=snapshot.level, source_version=snapshot.version,
    )

    async def present(public):
        plugin.inbox.present(public, actor=actor)

    selected = await guard.gate(operation, present=present, refresh=lambda: operation)
    async with plugin.sources.alease(actor, snapshot.version):
        current, route, owner = resolve()
        if current is not provider or route != project or principal != owner:
            raise SecurityDenied("记忆工具或目标已改变")
        if revision != guard.revision or guard.authorize(operation) is not True:
            raise SecurityDenied("记忆使用策略已改变")
        if selected["selector"] != fixed:
            raise SecurityDenied("记忆使用权限或目标已改变")
        arguments = {**fixed, **selected["body"]}
        check_arguments(provider, name, arguments)
        if project and name in {
            "agent_memory_conclude",
            "agent_memory_edit_md_file",
            "agent_memory_video_submit",
            "agent_memory_image_submit",
            "agent_memory_audio_submit",
        }:
            arguments["project"] = project
        result = await provider.handle_tool_call(name, arguments)
    return receipt(name, json.loads(result))


async def team_views(reader, actor, name, args, resolve):
    # TeamMemoryScene applies native target filters and membership checks. Discard
    # provider text and deliver only IDs independently readable by the bound SDK.
    provider, _, principal = resolve()
    check_arguments(provider, name, args)
    result = json.loads(await provider.handle_tool_call(name, args))
    if result.get("success") is not True:
        raise SecurityDenied("团队记忆查询未获授权")
    views = await asyncio.to_thread(reader.verified_items, actor, result[READS[name]])
    current, _, owner = resolve()
    if current is not provider or owner != principal:
        raise SecurityDenied("团队记忆主体已改变")
    return views
