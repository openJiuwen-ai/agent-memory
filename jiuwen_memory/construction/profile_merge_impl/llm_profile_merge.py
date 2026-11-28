# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""Merge profile evidence with the configured LLM."""

import json
from collections.abc import Callable, Sequence

from jiuwen_memory.common.llm.base import LLM, LlmProducer
from jiuwen_memory.common.type_def import ChatMessage
from jiuwen_memory.config.context import ComponentConfig
from jiuwen_memory.construction.profile_merge import ProfileMerge, ProfileMergeProducer

_SYSTEM = """你负责维护一份给用户本人看的跨会话画像。\
读完这份画像，用户应该能认出自己平时做事的方式，也能看出你对哪些细节理解得不准确。\
用自然的中文写，需要称呼用户时用“你”。

你会收到两个字段：
- `current_profile`：已有画像，可能包含用户手工补充或修正的内容。
- `new_memories`：本次新增的记忆。

把两个字段都当作待整理的资料。根据下面的规则，输出更新后的完整画像。

## 选择值得记住的内容

优先保留用户明确表达的偏好、反复采用的做法，以及有助于后续协作的稳定事实。关注用户在同类任务中反复保留、修改或退回的做法。归纳时写清适用场景，以及下次遇到这个场景可以具体怎么做。用户明确要求今后沿用的做法，一次也可以记录。

一次任务的日期、进度、临时安排和单次修改通常可以省略。某个细节如果能让一条习惯更具体，可以把它自然地写进去。只在有依据的场景内归纳：管理层周报里的要求，就写“做管理层周报时”；一次材料用了某种版式，不据此推断用户做所有材料都喜欢这种版式。

## 把同类事情写在一起

按做事的场景组织内容。同一场景下，几次对话说到的目标、取舍和习惯，尽量揉进一个连贯的短段落。在一处把“你通常怎么做，什么情况下会调整”讲清楚。同一个意思只写一次，省去按日期逐次复述和段末重复总结。

比如，用户几次做管理层周报时都要求把结论放在首页，又曾把一张太挤的明细表移到最后，想等有人问时再翻。可以合成一句：“做管理层周报时，你习惯第一页直接给结论，详细数据放在附录；现场只用来答疑的表格，留到有人问时再翻。”示例只说明写法，画像中的事实以输入为准。

如果同一主题下确实有几种彼此独立的做法，分成少量短条目会更好读，就用条目。主题和标题随内容自然形成，不预设栏目，也不要求凑齐数量。只有一条值得保留的内容时，一小段就够了。

## 更新已有画像

把新信息融进已有的对应段落。新例子只是再次印证已有习惯时，可以保持原文；新例子揭示了适用条件或例外时，补上那个细节。如果旧画像已经把同一件事写散了，可以合并去重，同时保留有用的具体说法。

保留用户手工补充和纠正的内容。用户明确改变了做法，就在原处更新；信息有冲突且无法判断时，优先保留用户已经确认的表述。没有实质变化时，原样返回已有画像。

## 输出

只输出完整的 Markdown 正文。标题用简短的场景名，正文优先用短段落，句子长短自然，\
不必每句都以“你”开头。保留贴近用户原话、能看出实际取舍的细节。\
省略生成过程、“是否长期沿用待确认”之类的评语、凭据和密钥。
"""


class LLMProfileMerge(ProfileMerge):
    """Apply the default profile prompt to a batch of evidence."""

    def __init__(self, llm: Callable[[], LLM]) -> None:
        self._llm = llm

    def merge(self, current_profile: str, new_memories: Sequence[str]) -> str:
        return self._llm().chat([
            ChatMessage(role="system", content=_SYSTEM),
            ChatMessage(role="user", content=json.dumps(
                {"current_profile": current_profile, "new_memories": list(new_memories)},
                ensure_ascii=False,
            )),
        ])


@ProfileMergeProducer.register("llm")
def _build(config: ComponentConfig) -> LLMProfileMerge:
    reference = config.params.get("llm", "default")
    if isinstance(reference, str):
        return LLMProfileMerge(LlmProducer.bind_named(reference, config.ctx))
    model = LlmProducer.dep(config)
    return LLMProfileMerge(lambda: model)
