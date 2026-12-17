"""Validated Swarm settings for the current detector and outbound boundaries."""

import hashlib
from dataclasses import dataclass

from ..agent_security import ApprovalChoice, EgressPolicy
from ..agent_security._validation import has_exact_type
from ..agent_security.detectors.rules import DEFAULT_RULES
from ..agent_security.hooks import Hook
from ..agent_security.inspection import create_text_inspector
from ..agent_security.runtime import encode_payload

_ACTIONS = {
    "ask": None,
    "continue": ApprovalChoice.CONTINUE_ORIGINAL,
    "redact": ApprovalChoice.SEND_REDACTED,
    "abort": ApprovalChoice.ABORT,
}
_OUTLETS = {
    Hook.BEFORE_LLM_CALL: "model",
    Hook.BEFORE_TOOL_CALL: "tools",
    Hook.BEFORE_AGENT_RESPONSE: "responses",
    Hook.BEFORE_AGENT_MESSAGE: "agents",
}
STRATEGIES = tuple(f"{name}_{level}" for name in _OUTLETS.values() for level in ("s2", "s3"))

_LABELS = {
    "credential.private_key": "私钥",
    "credential.aws_key": "AWS 访问密钥",
    "credential.github_pat": "GitHub 访问令牌",
    "credential.openai_key": "OpenAI API Key",
    "credential.google_api_key": "Google API Key",
    "credential.slack_token": "Slack 令牌",
    "credential.wechat_key": "微信密钥",
    "credential.jwt": "JWT",
    "credential.db_conn": "数据库连接串",
    "credential.bearer": "Bearer 令牌",
    "credential.labeled": "带标签的密码、密钥或令牌",
    "pii.phone_cn": "中国大陆手机号",
    "pii.email": "邮箱",
    "pii.id_card_cn": "中国居民身份证",
    "pii.bank_card": "银行卡号",
    "pii.plate_cn": "中国机动车车牌",
    "pii.passport_cn": "中国护照号",
    "pii.officer_id": "军官证件号",
    "pii.social_security_cn": "中国社保号码",
    "pii.ip_v4": "IPv4 地址",
    "pii.ip_v6": "IPv6 地址",
    "pii.person_name_cn": "带称谓的中文姓名",
    "pii.address_cn": "中国地址",
    "injection.prompt": "提示注入文本",
}
_GROUPS = {
    "pii": ("个人信息", "S2"),
    "credential": ("凭据", "S3"),
    "injection": ("提示注入", "observe"),
}
_CATEGORIES = tuple(dict.fromkeys(rule.category for rule in DEFAULT_RULES))


def _catalog():
    for name in _CATEGORIES:
        prefix = name.partition(".")[0]
        if name not in _LABELS or prefix not in _GROUPS:
            raise ValueError(f"unconfigured memoryVault detection category: {name}")
        group, level = _GROUPS[prefix]
        yield name, _LABELS[name], group, level


@dataclass(frozen=True)
class SwarmPolicySettings:
    model: bool
    tools: bool
    agents: bool
    # Each entry is (category, enabled, assigned level).
    categories: tuple[tuple[str, bool, str], ...]

    read_enabled: bool = True
    read_s2: bool = True
    read_s3: bool = False
    credential_use: bool = True
    model_s2: str = "continue"
    model_s3: str = "continue"
    tools_s2: str = "continue"
    tools_s3: str = "continue"
    responses: bool = True
    responses_s2: str = "continue"
    responses_s3: str = "continue"
    agents_s2: str = "continue"
    agents_s3: str = "continue"

    @property
    def original_levels(self):
        if not self.read_enabled:
            return frozenset()
        return frozenset(
            level for level, allowed in (("S2", self.read_s2), ("S3", self.read_s3)) if allowed
        )

    @classmethod
    def defaults(cls):
        active = {rule.category for rule in DEFAULT_RULES if rule.enabled}
        categories = tuple(
            (name, name in active, level) for name, _, _, level in _catalog()
        )
        return cls(True, True, True, categories)

    @classmethod
    def parse(cls, value):
        outlets = (
            *_OUTLETS.values(), "read_enabled", "read_s2", "read_s3", "credential_use",
        )
        if not has_exact_type(value, dict) or value.keys() != {*outlets, *STRATEGIES, "categories"}:
            raise ValueError("invalid protection policy")
        if not all(has_exact_type(value[key], bool) for key in outlets):
            raise ValueError("invalid memory use switch")
        if any(not isinstance(value[k], str) or value[k] not in _ACTIONS for k in STRATEGIES):
            raise ValueError("invalid memory egress strategy")
        categories = value["categories"]
        if not has_exact_type(categories, dict) or categories.keys() != set(_CATEGORIES):
            raise ValueError("unknown or missing detection category")
        parsed = []
        for name, _, _, default_level in _catalog():
            entry = categories[name]
            if not has_exact_type(entry, dict) or entry.keys() != {"enabled", "level"}:
                raise ValueError("invalid detection category")
            if not has_exact_type(entry["enabled"], bool):
                raise ValueError("invalid detection switch")
            levels = ("S1", "S2", "S3")
            if default_level == "observe":
                levels += ("observe",)
            if entry["level"] not in levels:
                raise ValueError("invalid detection level")
            parsed.append((name, entry["enabled"], entry["level"]))
        enabled = value["read_enabled"]
        return cls(
            value["model"], value["tools"], value["agents"], tuple(parsed), enabled,
            enabled and value["read_s2"], enabled and value["read_s3"], value["credential_use"],
            responses=value["responses"], **{key: value[key] for key in STRATEGIES},
        )

    def mapping(self):
        return {
            "read_enabled": self.read_enabled,
            "read_s2": self.read_enabled and self.read_s2,
            "read_s3": self.read_enabled and self.read_s3,
            "credential_use": self.credential_use,
            **{key: getattr(self, key) for key in STRATEGIES},
            **{key: getattr(self, key) for key in _OUTLETS.values()},
            "categories": {
                name: {"enabled": enabled, "level": level}
                for name, enabled, level in self.categories
            },
        }

    def permits_use(self, hook, level):
        return level in {"S1", "S2", "S3"} and getattr(self, _OUTLETS[hook])

    def inspector(self, *, protect_originals=False):
        enabled = {name for name, active, _ in self.categories if active}
        # A local rule exemption must not disclose a stored credential or a card preview.
        if protect_originals:
            enabled.update(name for name, _, _, level in _catalog() if level == "S3")
        return create_text_inspector(
            category_levels={
                name: level for name, active, level in self.categories
                if active and level != "observe"
            },
            rule_overrides={
                rule.name: {"enabled": rule.category in enabled} for rule in DEFAULT_RULES
            },
        )


def category_catalog():
    return [
        {"id": name, "label": label, "group": group} for name, label, group, _ in _catalog()
    ]


class SwarmEgressPolicy(EgressPolicy):
    """S3 本次原文候选仅对获准读取的主 Agent 及已启用的出口开放。"""

    def __init__(self, targets, settings, is_main):
        self._settings = settings
        self._is_main = is_main
        version = hashlib.sha256(encode_payload(settings.mapping()).encode()).hexdigest()
        super().__init__(targets, version=version)

    def automatic_choice(self, operation, inspection):
        outlet = _OUTLETS.get(operation.hook)
        level = max(operation.source_level, inspection.level)
        if not outlet or level == "S1":
            return None
        return _ACTIONS[getattr(self._settings, f"{outlet}_{level.lower()}")]

    def choices(self, operation, inspection):
        choices = super().choices(operation, inspection)
        if (inspection.level, operation.source_level) != ("S3", "S3"):
            return choices
        if not self._is_main(operation.actor) or "S3" not in self._settings.original_levels:
            return choices
        if (
            operation.hook in {Hook.BEFORE_LLM_CALL, Hook.BEFORE_TOOL_CALL}
            and self._settings.permits_use(operation.hook, "S3")
            and self._rules[operation.target].allow_original
        ):
            return (ApprovalChoice.CONTINUE_ORIGINAL, *choices)
        return choices
