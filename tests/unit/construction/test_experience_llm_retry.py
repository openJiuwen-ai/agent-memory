# Copyright (c) Huawei Technologies Co., Ltd. 2026. All rights reserved.
"""经验算子通过真实 OpenAI 适配器处理空响应，共用调用与解析重试预算。"""

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from jiuwen_memory.common.errors import LLMServiceError
from jiuwen_memory.common.experience import UtilityStore
from jiuwen_memory.common.llm.llm_impl.openai_llm import OpenAILLM
from jiuwen_memory.construction.appraiser_impl.experience_appraiser import ExperienceAppraiser
from jiuwen_memory.construction.curator_impl.experience_curator import ExperienceCurator
from jiuwen_memory.construction.experience import ExperienceConfig
from jiuwen_memory.construction.extractor_impl.experience_extractor import ExperienceExtractor
from jiuwen_memory.construction.index_builder import IndexBuilder
from jiuwen_memory.storage.kv_impl.in_memory_kv_store import InMemoryKVStore
from tests.support.whitebox import private

pytestmark = pytest.mark.unit


def _response(content):
    return SimpleNamespace(choices=[SimpleNamespace(message=SimpleNamespace(content=content))])


@pytest.fixture(scope="module")
def experience_llm():
    llm = OpenAILLM(model_name="test-model", api_key="test-key", default_max_tokens=8192)
    try:
        yield llm
    finally:
        llm.close()


@pytest.fixture(name="operator_call", params=["extract", "appraise", "curate"])
def fixture_operator_call(request, experience_llm, monkeypatch):
    """真实算子与适配器，每个用例独立替换网络返回值。"""
    create = MagicMock()
    monkeypatch.setattr(experience_llm.client.chat.completions, "create", create)
    kv = InMemoryKVStore()
    options = {"llm": experience_llm, "retry_backoff_ms": 0}
    if request.param == "curate":
        operator = ExperienceCurator(MagicMock(spec=IndexBuilder), UtilityStore(kv), **options)
    elif request.param == "appraise":
        operator = ExperienceAppraiser(
            kv=kv, experience=ExperienceConfig(), author_key="test-author-key", **options,
        )
    else:
        operator = ExperienceExtractor(kv=kv, experience=ExperienceConfig(), **options)
    return request.param, private(operator, "_call_llm"), create


@pytest.mark.parametrize("content", [None, "", " \n\t"])
def test_empty_content_preserves_operator_semantics(operator_call, content):
    operation, call, create = operator_call
    create.return_value = _response(content)
    if operation == "extract":
        assert call("system", "trajectory") == {}, "经验抽取空正文按无候选成功"
        assert create.call_count == 1, "允许的空正文不触发重试"
    else:
        with pytest.raises(LLMServiceError, match="automatic retries have ended") as caught:
            call("system", "trajectory")
        assert create.call_count == 2, "评价和整理的空正文最多额外重试一次"
        assert not caught.value.retryable, "空响应失败后不建议调用方再次重试"


def test_empty_choices_is_never_an_empty_result(operator_call):
    _, call, create = operator_call
    create.return_value = SimpleNamespace(choices=[])
    with pytest.raises(LLMServiceError, match="automatic retries have ended") as caught:
        call("system", "trajectory")
    assert create.call_count == 2, "缺失 choices 不适用经验抽取的空结果兜底"
    assert not caught.value.retryable


@pytest.mark.parametrize("responses, calls", [
    (["not json", "{}"], 2),
    (["[]", "{}"], 2),
    (["{}"], 1),
])
def test_json_parsing_still_retries_and_recovers(operator_call, responses, calls):
    operation, call, create = operator_call
    create.side_effect = [_response(content) for content in responses]
    assert call("system", "trajectory") == {}, "无效 JSON 后的合法对象可以正常返回"
    assert create.call_count == calls, "调用和解析只使用一层重试"
    expected = 16384 if operation == "curate" else 4096
    assert all(c.kwargs["max_tokens"] == expected for c in create.call_args_list)


@pytest.mark.parametrize("responses", [
    [SimpleNamespace(choices=[]), _response("not json"), SimpleNamespace(choices=[])],
    [_response("not json"), _response("not json"), SimpleNamespace(choices=[])],
])
def test_parse_and_empty_failures_share_one_budget(operator_call, responses):
    _, call, create = operator_call
    create.side_effect = responses
    with pytest.raises(LLMServiceError, match="automatic retries have ended") as caught:
        call("system", "trajectory")
    assert create.call_count == 3, "解析失败不重置空响应机会，也不突破总预算"
    assert not caught.value.retryable
