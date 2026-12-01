"""检索层（S12-4）的测试。

重点不测"能不能搜到"（那是 Milvus 的事），而测**边界**：

    精排接口挂了怎么办？
    候选比要的还少怎么办？
    配置里把精排关掉怎么办？
    接口返回了不存在的下标怎么办？

这四种情况在正常路径上永远不出现，但一出现就是线上事故，
而且症状都很像"AI 突然变笨了"，不测就得靠猜。

全部离线：embed_query 被替换，Milvus 是假的，rerank 走 MockTransport。

注意（S13-1 起）：检索层改成批量向量化接口 embed_texts，
本文件替换的也是它 —— 不再是 embed_query。
"""

from __future__ import annotations

import json

import httpx
import pytest

from app.core.config import settings
from app.rag import retrieve as R

DIM = 8


# ── 假件 ────────────────────────────────────────────────


class FakeMilvus:
    """只实现 store.search 用到的那两个方法。"""

    def __init__(self, rows: list[dict]):
        self.rows = rows
        self.calls: list[tuple[str, dict]] = []

    def load_collection(self, name: str) -> None:
        self.calls.append(("load_collection", {"name": name}))

    def search(self, **kwargs):
        self.calls.append(("search", kwargs))
        return [self.rows]

    def last_search(self) -> dict:
        for name, kwargs in reversed(self.calls):
            if name == "search":
                return kwargs
        raise AssertionError("没有调用过 search")


def row(source: str, idx: int, score: float) -> dict:
    """按 Milvus 的返回结构造一条命中。"""
    return {
        "distance": score,
        "entity": {
            "source": source,
            "heading": f"{source} 的标题 {idx}",
            "content": f"{source} 的正文 {idx}",
            "chunk_index": idx,
        },
    }


def rerank_http(handler):
    """把 handler(payload) 包成一个 httpx client。"""

    def wrapped(request: httpx.Request) -> httpx.Response:
        return handler(json.loads(request.content))

    return httpx.AsyncClient(transport=httpx.MockTransport(wrapped))


def ok_rerank(pairs: list[tuple[int, float]]):
    """正常响应：给候选下标和分数。"""

    def handler(payload):
        assert payload["query"]
        return httpx.Response(
            200,
            json={
                "results": [
                    {"index": i, "relevance_score": s} for i, s in pairs
                ]
            },
        )

    return rerank_http(handler)


@pytest.fixture(autouse=True)
def _env(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(settings, "milvus_uri", "http://fake:19530")
    monkeypatch.setattr(settings, "milvus_token", "test-token")
    monkeypatch.setattr(settings, "milvus_collection", "test_docs")
    monkeypatch.setattr(settings, "embedding_api_base", "http://fake/v1")
    monkeypatch.setattr(settings, "embedding_api_key", "test-key")
    monkeypatch.setattr(settings, "rerank_model", "test-reranker")


@pytest.fixture(autouse=True)
def _fake_embed(monkeypatch: pytest.MonkeyPatch) -> None:
    """检索只需要向量，不需要真打接口。

    S13-1 之后检索层改用**批量**接口（多条查询一次编码，见 retrieve.py），
    所以这里替换的是 embed_texts，而不是 embed_query。
    """

    async def fake_embed(texts: list[str], **kwargs) -> list[list[float]]:
        return [[0.1] * DIM for _ in texts]

    monkeypatch.setattr(R, "embed_texts", fake_embed)


# ── 正常路径 ─────────────────────────────────────────────


@pytest.mark.asyncio
async def test_rerank_reorders_and_truncates() -> None:
    """精排后按 rerank 分排序，并按 top_k 截断。

    这是整套机制存在的理由：向量顺序是 0,1,2,3,4,5，
    rerank 说真正相关的是 2、0、4 —— 必须听 rerank 的。
    """
    milvus = FakeMilvus([row("a.md", i, 0.9 - i * 0.05) for i in range(6)])
    http = ok_rerank([(2, 0.99), (0, 0.70), (4, 0.55)])

    got = await R.search_docs(
        "问题", top_k=3, recall=6, milvus_client=milvus, http_client=http
    )

    assert [r.chunk_index for r in got] == [2, 0, 4]
    assert all(r.reranked for r in got)
    # 向量分要留着，才能回答"重排前后变了多少"
    assert got[0].vector_score == pytest.approx(0.9 - 2 * 0.05)
    assert got[0].score == pytest.approx(0.99)


@pytest.mark.asyncio
async def test_rerank_sends_heading_plus_content() -> None:
    """送给精排的文本要带标题。

    只送正文的话，"为什么不做摘要"这种片段单看不知道在讲哪件事，
    精排没有判断依据。
    """
    seen: list[str] = []

    def handler(payload):
        seen.extend(payload["documents"])
        return httpx.Response(200, json={"results": [{"index": 0, "relevance_score": 0.9}]})

    milvus = FakeMilvus([row("a.md", i, 0.9) for i in range(4)])
    await R.search_docs(
        "问题", top_k=2, recall=4, milvus_client=milvus, http_client=rerank_http(handler)
    )

    assert len(seen) == 4
    assert "标题" in seen[0] and "正文" in seen[0]


# ── 降级路径（最重要）────────────────────────────────────


@pytest.mark.asyncio
async def test_degrades_to_vector_order_when_rerank_fails() -> None:
    """精排接口 500 → 退回向量顺序，不能整个检索失败。

    外部服务抽风时，用户看到的应该是"答案差一点"，
    而不是"AI 什么都不会"。
    """
    milvus = FakeMilvus([row("a.md", i, 0.9 - i * 0.1) for i in range(5)])
    http = rerank_http(lambda payload: httpx.Response(500, json={"error": "boom"}))

    got = await R.search_docs(
        "问题", top_k=3, recall=5, milvus_client=milvus, http_client=http
    )

    assert [r.chunk_index for r in got] == [0, 1, 2]   # 向量原序
    assert not any(r.reranked for r in got)            # 明确标记没精排过


@pytest.mark.asyncio
async def test_degrades_when_rerank_returns_only_bad_indices() -> None:
    """精排返回的下标对不上候选列表 → 同样降级。

    这类脏数据来自网关版本差异，直接用会 IndexError，
    或者更糟：把错的片段当成答案。
    """
    milvus = FakeMilvus([row("a.md", i, 0.9) for i in range(5)])

    got = await R.search_docs(
        "问题", top_k=2, recall=5,
        milvus_client=milvus, http_client=ok_rerank([(99, 0.9), (-1, 0.8)]),
    )

    assert [r.chunk_index for r in got] == [0, 1]
    assert not any(r.reranked for r in got)


@pytest.mark.asyncio
async def test_degrades_when_rerank_returns_empty() -> None:
    """空结果也走降级，不能返回空列表。"""
    milvus = FakeMilvus([row("a.md", i, 0.9) for i in range(5)])
    http = rerank_http(lambda payload: httpx.Response(200, json={"results": []}))

    got = await R.search_docs(
        "问题", top_k=2, recall=5, milvus_client=milvus, http_client=http
    )
    assert len(got) == 2


# ── 跳过精排的两种情况 ───────────────────────────────────


@pytest.mark.asyncio
async def test_skips_rerank_when_candidates_not_more_than_top_k() -> None:
    """候选只有 2 条、要 5 条 → 精排没得选，别浪费一次调用。"""
    milvus = FakeMilvus([row("a.md", 0, 0.9), row("a.md", 1, 0.8)])

    def boom(payload):
        raise AssertionError("候选不足时不该调用 rerank")

    got = await R.search_docs(
        "问题", top_k=5, recall=5, milvus_client=milvus, http_client=rerank_http(boom)
    )

    assert len(got) == 2
    assert not any(r.reranked for r in got)


@pytest.mark.asyncio
async def test_skips_rerank_when_model_not_configured(monkeypatch) -> None:
    """rerank_model 留空 = 主动关掉精排（应急开关）。"""
    monkeypatch.setattr(settings, "rerank_model", "")
    milvus = FakeMilvus([row("a.md", i, 0.9 - i * 0.1) for i in range(6)])

    def boom(payload):
        raise AssertionError("关掉精排后不该调用 rerank")

    got = await R.search_docs(
        "问题", top_k=3, recall=6, milvus_client=milvus, http_client=rerank_http(boom)
    )

    assert [r.chunk_index for r in got] == [0, 1, 2]


# ── 参数与空库 ───────────────────────────────────────────


@pytest.mark.asyncio
async def test_recall_never_smaller_than_top_k() -> None:
    """recall 传得比 top_k 小 → 自动抬到 top_k。

    否则"要 10 条"和"只召回 3 条"同时成立，逻辑上无解。
    """
    milvus = FakeMilvus([row("a.md", i, 0.9) for i in range(10)])

    await R.search_docs(
        "问题", top_k=10, recall=3, milvus_client=milvus, http_client=ok_rerank([(0, 0.9)])
    )

    assert milvus.last_search()["limit"] == 10


@pytest.mark.asyncio
async def test_empty_library_returns_empty() -> None:
    """空库返回空列表，不抛异常（第一次灌库前就是这个状态）。"""
    got = await R.search_docs("问题", milvus_client=FakeMilvus([]))
    assert got == []


@pytest.mark.asyncio
async def test_rejects_bad_arguments() -> None:
    """空问题 / 非正数 top_k 要在入口就报错。"""
    with pytest.raises(ValueError):
        await R.search_docs("   ", milvus_client=FakeMilvus([]))
    with pytest.raises(ValueError):
        await R.search_docs("问题", top_k=0, milvus_client=FakeMilvus([]))
    with pytest.raises(ValueError):
        await R.search_docs("问题", recall=0, milvus_client=FakeMilvus([]))