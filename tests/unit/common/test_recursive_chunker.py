"""RecursiveChunker 单元测试。

验证递归分块的核心逻辑：
- 按分隔符层级递归切分
- 碎片合并
- overlap 回溯
- 空文本处理
- start/end 偏移准确性
- 长文本多 chunk 分组
"""

from jiuwen_memory.common.base import PluginType
from jiuwen_memory.common.chunker.chunker_impl.recursive_chunker import RecursiveChunker

# ---------------------------------------------------------------------------
# 通用 helper
# ---------------------------------------------------------------------------


def _make_chunker(
    chunk_size: int = 200,
    overlap: int = 50,
    min_chunk: int = 10,
    separators=None,
) -> RecursiveChunker:
    return RecursiveChunker(
        chunk_size_chars=chunk_size,
        overlap_chars=overlap,
        min_chunk_chars=min_chunk,
        separators=separators,
    )


# ---------------------------------------------------------------------------
# 测试
# ---------------------------------------------------------------------------


def test_plugin_type():
    """RecursiveChunker.plugin_type() 返回 CHUNKER。"""
    chunker = _make_chunker()
    assert chunker.plugin_type() == PluginType.CHUNKER


def test_health():
    """RecursiveChunker.health() 正常时不抛异常。"""
    chunker = _make_chunker()
    assert chunker.health() is None


def test_empty_text():
    """空文本 → 返回空列表。"""
    chunker = _make_chunker()
    assert chunker.chunk("", "u1") == []
    assert chunker.chunk("   ", "u1") == []


def test_short_text_single_chunk():
    """短文本（字符数 ≤ chunk_size）→ 返回单个 chunk。"""
    chunker = _make_chunker(chunk_size=200)
    text = "用户偏好 Python"
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) == 1
    assert chunks[0].text == text
    assert chunks[0].seq == 0
    assert chunks[0].unit_id == "u1"
    assert chunks[0].start == 0
    assert chunks[0].end == len(text)
    assert chunks[0].id == "0"


def test_paragraph_split():
    """双换行段落分隔 → 每个段落独立 chunk。"""
    chunker = _make_chunker(chunk_size=30)
    text = (
        "第一段内容关于Python编程语言和数据分析工具。\n\n"
        "第二段内容关于Java虚拟机和Spring框架。\n\n"
        "第三段内容关于Go语言的并发模型和goroutine。"
    )
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) >= 2
    all_text = "".join(c.text for c in chunks)
    assert "Python" in all_text
    assert "Java" in all_text
    assert "Go" in all_text


def test_sentence_split():
    """长段落 → 降级到句子分隔。"""
    chunker = _make_chunker(chunk_size=50, overlap=10)
    text = "".join(
        [
            "用户偏好Python编程语言。用户也喜欢Java虚拟机。",
            "用户不喜欢C加加语言。用户认为Go并发很好用。",
        ]
    )
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) >= 2
    for c in chunks:
        assert c.token_count <= chunker.chunk_size + 20


def test_overlap_between_chunks():
    """相邻 chunk 之间有 overlap（共享文本片段）。"""
    chunker = _make_chunker(chunk_size=50, overlap=20)
    text = (
        "句子A关于Python编程语言。句子B关于Java虚拟机和框架。"
        "句子C关于Go语言并发编程。句子D关于Rust内存安全。"
    )
    chunks = chunker.chunk(text, "u1")

    if len(chunks) >= 2:
        import re

        overlap_found = False
        for i in range(len(chunks) - 1):
            tail_words = set(re.findall(r"\w+", chunks[i].text))
            head_words = set(re.findall(r"\w+", chunks[i + 1].text))
            common = tail_words & head_words
            if common:
                overlap_found = True
        assert overlap_found, "相邻 chunk 之间应有 overlap"


def test_chunk_id_with_unit_id():
    """chunk id 为分块顺序编号（纯数字序号）。"""
    chunker = _make_chunker(chunk_size=30)
    text = "".join(
        [
            "这是一段足够长的文本，包含多个句子和段落。",
            "第一句关于Python。第二句关于Java。第三句关于Go。",
        ]
    )
    chunks = chunker.chunk(text, "unit42")

    for i, c in enumerate(chunks):
        assert c.id == str(i)
        assert c.unit_id == "unit42"


def test_chunk_id_without_unit_id():
    """chunk id 与 unit_id 无关，始终为纯数字序号。"""
    chunker = _make_chunker(chunk_size=30)
    text = "这是第一句关于Python。这是第二句关于Java。"
    chunks = chunker.chunk(text, "")

    for i, c in enumerate(chunks):
        assert c.id == str(i)


def test_start_end_offsets():
    """chunk 的 start/end 偏移指向原文中的正确位置。"""
    chunker = _make_chunker(chunk_size=200)
    text = "Hello world."
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) == 1
    assert chunks[0].start == 0
    assert chunks[0].end == len(text)


def test_start_end_offsets_multi_chunk():
    """多 chunk 时 start/end 偏移仍然准确。"""
    chunker = _make_chunker(chunk_size=50, overlap=10)
    text = "第一句话的内容。第二句话的内容。第三句话的内容。第四句话的内容。"
    chunks = chunker.chunk(text, "u1")

    for c in chunks:
        assert c.start >= 0
        assert c.end <= len(text)
        assert c.start < c.end


def test_metadata_passthrough():
    """metadata 从 chunk() 入参透传到每个 Chunk。"""
    chunker = _make_chunker(chunk_size=200)
    text = "Hello"
    meta = {"tier": "episodic", "scope": "test/alice"}
    chunks = chunker.chunk(text, "u1", metadata=meta)

    assert len(chunks) == 1
    assert chunks[0].metadata == meta


def test_seq_numbering():
    """chunk 的 seq 从 0 开始递增。"""
    chunker = _make_chunker(chunk_size=50, overlap=10)
    text = "".join(
        [
            "句子一关于Python编程。句子二关于Java虚拟机。",
            "句子三关于Go并发。句子四关于Rust安全。",
        ]
    )
    chunks = chunker.chunk(text, "u1")

    for i, c in enumerate(chunks):
        assert c.seq == i


def test_custom_separators():
    """自定义分隔符层级：通过构造函数传入。"""
    chunker = _make_chunker(chunk_size=20, overlap=5, min_chunk=1, separators=[[" "]])
    text = "word1 word2 word3 word4 word5 word6 word7 word8"
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) >= 2
    for c in chunks:
        assert c.token_count > 0


def test_no_separator_fallback():
    """文本中无任何分隔符 → 返回单个 chunk（整段）。"""
    chunker = _make_chunker(chunk_size=200)
    text = "这是一段没有任何分隔符的连续中文文本"
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) == 1
    assert chunks[0].text == text


def test_mixed_chinese_english():
    """中英文混合文本正确切分。"""
    chunker = _make_chunker(chunk_size=40, overlap=10)
    text = (
        "用户偏好Python进行数据分析，经常使用NumPy和Pandas库。\n\n"
        "Agent喜欢用Java写脚本，Spring框架很好用。\n\n"
        "系统报错内存泄漏，需要排查问题。"
    )
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) >= 2
    all_text = "".join(c.text for c in chunks)
    assert "Python" in all_text
    assert "Java" in all_text


def test_deep_recursion():
    """深层递归：一段超长 → 句子 → 短语 → 空格逐级降级。"""
    chunker = _make_chunker(chunk_size=30, overlap=5, min_chunk=5)
    text = (
        "This is a very long paragraph with multiple sentences, each containing several words, "
        "and some commas too. More text here. And even more."
    )
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) >= 3
    for c in chunks:
        assert c.token_count <= chunker.chunk_size + 20


def test_deterministic_output():
    """相同输入产出相同结果（幂等性）。"""
    chunker = _make_chunker(chunk_size=60, overlap=15)
    text = "".join(
        [
            "第一句话关于Python。第二句话关于Java。第三句话关于Go。",
            "第四句话关于Rust。第五句话关于C。",
        ]
    )

    result1 = chunker.chunk(text, "u1")
    result2 = chunker.chunk(text, "u1")

    assert len(result1) == len(result2)
    for c1, c2 in zip(result1, result2):
        assert c1.text == c2.text
        assert c1.start == c2.start
        assert c1.end == c2.end
        assert c1.seq == c2.seq


def test_long_text_without_separators_is_hard_split():
    """无任何分隔符的超长文本必须硬截断，不能整段成为一个超长 chunk。

    压缩 JSON / base64 / 无标点长句在记忆内容里并不少见，embedding 窗口
    依赖 chunk_size 上限；整段返回会让下游 embedder 截断或报错。
    """
    chunker = _make_chunker(chunk_size=100, overlap=20, min_chunk=10)
    text = "x" * 1000
    chunks = chunker.chunk(text, "u1")

    assert len(chunks) == 10
    assert all(c.token_count <= 100 for c in chunks)
    assert "".join(c.text for c in chunks) == text
    assert chunks[0].start == 0
    assert chunks[-1].end == len(text)
    for previous, current in zip(chunks, chunks[1:]):
        assert current.start == previous.end


def test_zero_overlap_does_not_duplicate_boundary_text():
    """overlap_chars=0 表示不重叠，拼接结果必须与原文严格一致。"""
    chunker = _make_chunker(chunk_size=20, overlap=0, min_chunk=1, separators=[[" "]])
    text = "word " * 10
    chunks = chunker.chunk(text, "u1")

    assert all(c.token_count <= 20 for c in chunks)
    assert "".join(c.text for c in chunks) == text


def test_merge_small_does_not_exceed_chunk_size() -> None:
    """A separator split plus a small tail must not be merged past the cap."""
    chunker = _make_chunker(chunk_size=100, overlap=0, min_chunk=10)
    text = "a" * 98 + "。" + "b" * 5

    chunks = chunker.chunk(text)

    assert chunks
    assert all(len(chunk.text) <= 100 for chunk in chunks)
    assert all(chunk.token_count <= 100 for chunk in chunks)


def test_overlap_respects_remaining_budget_instead_of_dropping_all():
    """Issue #807: overlap 按下一块剩余预算截断，尽量保留能放下的尾部片段。"""
    # 前三个片段分别 30/30/20 字（合计 80 <= 100），下一片段 60 字；
    # 剩余预算为 100 - 60 = 40，虽放不下 30+20=50，但应保留最后 20 字片段作为 overlap。
    p1 = "A" * 28 + "\n\n"
    p2 = "B" * 28 + "\n\n"
    p3 = "C" * 18 + "\n\n"
    p4 = "D" * 60
    text = p1 + p2 + p3 + p4
    chunker = RecursiveChunker(chunk_size_chars=100, overlap_chars=60, min_chunk_chars=10)
    chunks = chunker.chunk(text, unit_id="u1")

    assert len(chunks) == 2
    for c in chunks:
        assert len(c.text) <= 100
        assert c.token_count == len(c.text)
        assert text[c.start:c.end] == c.text
    assert chunks[1].text == p3 + p4
    assert chunks[1].start < chunks[0].end


def test_overlap_with_whitespace_only_segment_preserves_exact_slice():
    """含纯空白被丢弃片段时，overlap 回溯不跨空白缺口，确保 text[start:end] == chunk.text。"""
    # 场景 1：30+30+20 后紧跟 3 字符纯空白缺口再接 60 字符新片段，剩余预算 40 本可容纳 20，
    # 但因存在空白缺口必须停止回溯，避免 [60:143] 跨过被丢弃的纯空白。
    p1 = "A" * 28 + "\n\n"
    p2 = "B" * 28 + "\n\n"
    p3 = "C" * 18 + "\n\n"
    gap = " \n\n"
    p4 = "D" * 60
    text_gap_before_next = p1 + p2 + p3 + gap + p4
    chunker = RecursiveChunker(chunk_size_chars=100, overlap_chars=60, min_chunk_chars=10)
    chunks = chunker.chunk(text_gap_before_next, unit_id="u1")

    assert len(chunks) == 2
    assert chunks[1].start == len(p1 + p2 + p3 + gap)
    assert chunks[1].end == len(text_gap_before_next)
    assert chunks[1].text == p4
    assert text_gap_before_next[chunks[1].start:chunks[1].end] == chunks[1].text

    # 场景 2：空白缺口在前、尾部仍有与下一片段连续的 20 字符片段，应保留连续重叠并在缺口处停止。
    q1 = "A" * 38 + "\n\n"
    q2 = "B" * 18 + "\n\n"
    q3 = "C" * 18 + "\n\n"
    q4 = "D" * 45
    text_gap_mid = q1 + gap + q2 + q3 + q4
    chunks_mid = chunker.chunk(text_gap_mid, unit_id="u2")

    assert len(chunks_mid) == 2
    assert chunks_mid[1].text == q2 + q3 + q4
    assert chunks_mid[1].start < chunks_mid[0].end
    assert text_gap_mid[chunks_mid[1].start:chunks_mid[1].end] == chunks_mid[1].text
