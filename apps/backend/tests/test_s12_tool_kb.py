"""search_docs 工具（S12-5）的测试。

测的重点是**模型看到什么**，不是检索本身准不准（那是 S12-4 的事）。

三类必须钉住的行为：
  1. 每条都带出处 —— 没有出处，回答就没法核对，等于没查
  2. 正文有上限 —— 检索结果挤爆上下文，比检索不到更糟
  3. 失败要变成一句人话 —— 抛异常给模型，它会一直重试到回合耗尽
"""

from __future__ import annotations

import json

import pytest

from app.agent.tools import ALL_TOOLS, execute
from app.agent.tools import kb
from app.rag.retrieve import Retrieved


def hit(i: int, *, source: str = "step-08.md", heading: str = "三、取消传播") -> Retrieved:
    return Retrieved(
        score=0.9 - i * 0.01,
        vector_score=0.8 - i * 0.01,
        source=source,
        heading=heading,
        content=f"第 {i} 条的正文内容。" * 10,
        chunk_index=i,
        reranked=True,
    )


@pytest.fixture()
def fake_search(monkeypatch: pytest.MonkeyPatch):
    """替换检索函数，记录调用参数。"""

    calls: list[dict] = []

    async def _search(query: str, *, top_k: int = 5, **_kw):
        calls.append({"query": query, "top_k": top_k})
        return [_make_item(i) for i in range(top_k)]

    _make_item = hit
    monkeypatch.setattr(kb, "search_docs", _search)
    return calls


# ── 输出格式 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_output_carries_source_and_heading(fake_search) -> None:
    """每条结果必须带"文件名 · 章节"，并提醒模型引用出处。"""
    out = await kb.run_search_docs({"query": "取消传播怎么做的", "top_k": 3})

    assert "step-08.md" in out
    assert "三、取消传播" in out
    assert "第 0 条的正文内容。" in out
    assert "出处" in out          # 有引导模型标注来源的句子
    assert "[1]" in out and "[3]" in out


@pytest.mark.asyncio
async def test_entries_beyond_limit_are_title_only(monkeypatch) -> None:
    """超过 5 条的部分只给标题。

    这是刻意的取舍：正文给全更准，但 10 条全长正文约 6k token，
    会把对话历史挤掉。超出部分留标题，模型需要时用 read_file 去读。
    """

    async def _search(query: str, *, top_k: int = 5, **_kw):
        return [hit(i) for i in range(top_k)]

    monkeypatch.setattr(kb, "search_docs", _search)

    out = await kb.run_search_docs({"query": "随便问点", "top_k": 8})

    # 前 5 条有正文
    assert "第 4 条的正文内容。" in out
    # 第 6 条之后没有正文，但标题还在
    assert "正文略" in out
    assert out.count("正文略") == 3          # 第 6、7、8 条


@pytest.mark.asyncio
async def test_empty_result_says_what_to_do(monkeypatch) -> None:
    """空结果不能只回一个空字符串 —— 模型会以为工具坏了。"""

    async def _search(query: str, *, top_k: int = 5, **_kw):
        return []

    monkeypatch.setattr(kb, "search_docs", _search)
    out = await kb.run_search_docs({"query": "库里没有的东西"})

    assert "没有找到" in out
    assert "换个说法" in out


# ── 参数 ─────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_top_k_is_clamped(fake_search) -> None:
    """模型可能要求 50 条，要挡在上限；0 或负数抬到 1。"""
    await kb.run_search_docs({"query": "问题", "top_k": 50})
    await kb.run_search_docs({"query": "问题", "top_k": 0})
    await kb.run_search_docs({"query": "问题", "top_k": "不是数字"})

    assert [c["top_k"] for c in fake_search] == [kb.MAX_TOP_K, 1, kb.DEFAULT_TOP_K]


@pytest.mark.asyncio
async def test_empty_query_rejected(fake_search) -> None:
    """空 query 直接拒绝，不打网络。"""
    out = await kb.run_search_docs({"query": "   "})
    assert "不能为空" in out
    assert fake_search == []


# ── 失败降级 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_retrieval_failure_becomes_friendly_message(monkeypatch) -> None:
    """Milvus 连不上时，给模型一句能指导它下一步的话。

    为什么不能直接抛：抛出去模型看到 ConnectionError，
    它大概率会重试 —— 库挂了重试只会把 8 个回合全耗在这上面。
    """

    async def _boom(query: str, *, top_k: int = 5, **_kw):
        raise ConnectionError("Milvus 连不上")

    monkeypatch.setattr(kb, "search_docs", _boom)
    out = await kb.run_search_docs({"query": "问题"})

    assert "暂时不可用" in out
    assert "ConnectionError" in out
    assert "不要重试" in out
    # 关键：必须以「错误：」开头，否则 loop.py 会把它当成成功的一次调用，
    # 前端显示绿色卡片 —— 用户以为查到了东西。
    assert out.startswith("错误：")


# ── 注册与分发 ───────────────────────────────────────────


def test_registered_with_valid_schema() -> None:
    """工具必须真的注册进 ALL_TOOLS，schema 符合 OpenAI 格式。"""
    names = [t.name for t in ALL_TOOLS]
    assert "search_docs" in names

    schema = kb.SEARCH_DOCS.schema()
    assert schema["type"] == "function"
    fn = schema["function"]
    assert fn["name"] == "search_docs"
    assert "query" in fn["parameters"]["properties"]
    assert fn["parameters"]["required"] == ["query"]
    # 描述是模型判断"什么时候用"的唯一依据，不能是空的
    assert len(fn["description"]) > 30


@pytest.mark.asyncio
async def test_execute_dispatches_by_name(fake_search) -> None:
    """走完整的 execute 路径：JSON 参数进，文本结果出。"""
    out = await execute("search_docs", json.dumps({"query": "限流怎么做的", "top_k": 2}))

    assert "step-08.md" in out
    assert fake_search[0]["query"] == "限流怎么做的"