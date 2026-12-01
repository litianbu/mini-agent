"""query 改写 + 多查询召回 的离线测试。

全部离线：向量化/精排/改写 三个接口都用 MockTransport 假造，
Milvus 用 FakeMilvus。跑测试不花钱、不联网。

这里最要紧的一条断言是「**精排仍然用原问题**」——
如果哪天有人图省事把 rerank 的 query 换成改写后的句子，
用户会得到"排序看起来很有道理、但答非所问"的结果，
而且不会有任何报错。
"""

import json

import httpx
import pytest

from app.core.config import settings
from app.rag.retrieve import search_docs
from app.rag.rewrite import _clean, rewrite_queries

DIM = settings.embedding_dimension


def vec(first: float) -> list[float]:
    """造一个合规维度的向量，第一个分量用来区分"这条向量是为哪句查询算的"。"""
    return [first] + [0.0] * (DIM - 1)


class FakeMilvus:
    """按查询向量的第一个分量，返回不同的候选集。

    这样能在不碰真库的前提下模拟：
    "原问题召回 A、B；改写一召回 B、C（B 重复）；改写二召回 D"。
    """

    def __init__(self, table: dict[int, list[tuple[float, str, str, str, int]]]) -> None:
        self.table = table
        self.searches = 0

    def load_collection(self, name: str) -> None:  # noqa: D401 - 假的，幂等即可
        pass

    def search(self, *, collection_name, data, filter, limit, output_fields, search_params):
        self.searches += 1
        key = int(data[0][0])
        rows = self.table.get(key, [])[:limit]
        return [
            [
                {
                    "distance": score,
                    "entity": {
                        "source": source,
                        "heading": heading,
                        "content": content,
                        "chunk_index": idx,
                    },
                }
                for (score, source, heading, content, idx) in rows
            ]
        ]


def make_transport(
    *,
    rewrite_text: str,
    embed_inputs: list[list[str]],
    rerank_payloads: list[dict],
    chat_status: int = 200,
) -> httpx.MockTransport:
    """三个接口一起假造：改写（chat）/ 向量化（embeddings）/ 精排（rerank）。"""

    def handler(request: httpx.Request) -> httpx.Response:
        url = str(request.url)

        if url.endswith("/chat/completions"):
            if chat_status != 200:
                return httpx.Response(chat_status, json={"error": "boom"})
            return httpx.Response(
                200, json={"choices": [{"message": {"content": rewrite_text}}]}
            )

        if url.endswith("/embeddings"):
            inputs = json.loads(request.content)["input"]
            embed_inputs.append(list(inputs))
            return httpx.Response(
                200,
                json={
                    "data": [
                        {"index": i, "embedding": vec(float(i))}
                        for i in range(len(inputs))
                    ]
                },
            )

        if url.endswith("/rerank"):
            body = json.loads(request.content)
            rerank_payloads.append(body)
            n = len(body["documents"])
            return httpx.Response(
                200,
                json={
                    "results": [
                        {"index": i, "relevance_score": 1.0 - i * 0.1}
                        for i in range(min(n, body["top_n"]))
                    ]
                },
            )

        raise AssertionError(f"测试里出现了没预料到的请求：{url}")

    return httpx.MockTransport(handler)


# ── _clean：把模型输出收拾干净 ────────────────────────────


def test_clean_去掉编号引号并丢弃与原句相同的():
    raw = "1. 限流的实现\n2. 超时配置\n- 「限流的实现」\n"
    out = _clean(raw, question="限流的实现", max_queries=5)
    # 第 1 条和原句相同 → 丢掉；第 3 条也是原句 → 丢掉
    assert out == ["超时配置"]


def test_clean_尊重上限并且跳过空行():
    raw = "一、\n第一条\n第二条\n第三条"
    out = _clean(raw, question="原问题", max_queries=2)
    assert len(out) == 2
    assert out == ["第一条", "第二条"]


# ── rewrite_queries：失败不能伤到检索 ─────────────────────


@pytest.mark.asyncio
async def test_改写成功返回额外查询():
    transport = make_transport(
        rewrite_text="限流怎么实现\n超时怎么配置", embed_inputs=[], rerank_payloads=[]
    )
    async with httpx.AsyncClient(transport=transport) as client:
        got = await rewrite_queries("限流和超时", client=client)

    assert got == ["限流怎么实现", "超时怎么配置"]


@pytest.mark.asyncio
async def test_接口挂了返回空列表而不是抛异常():
    transport = make_transport(
        rewrite_text="", embed_inputs=[], rerank_payloads=[], chat_status=500
    )
    async with httpx.AsyncClient(transport=transport) as client:
        got = await rewrite_queries("限流和超时", client=client)

    # 关键：改写失败只是一句"没有额外查询"，检索该怎么走还怎么走
    assert got == []


@pytest.mark.asyncio
async def test_模型返回空内容时也不报错():
    transport = make_transport(rewrite_text="   \n\n", embed_inputs=[], rerank_payloads=[])
    async with httpx.AsyncClient(transport=transport) as client:
        assert await rewrite_queries("限流", client=client) == []


@pytest.mark.asyncio
async def test_空问题直接返回不调接口():
    # 不传 client：如果它真去发请求，这里会因为没有网络而失败
    assert await rewrite_queries("") == []


# ── search_docs(rewrite=True)：多查询召回 ────────────────


TABLE = {
    # 原问题（第 0 条向量）召回 A、B
    0: [
        (0.90, "step-08.md", "限流", "会话级互斥锁", 1),
        (0.80, "step-08.md", "超时", "两个超时叠加", 2),
    ],
    # 改写一：B（重复）+ C
    1: [
        (0.88, "step-08.md", "超时", "两个超时叠加", 2),
        (0.85, "step-07.md", "裁剪", "滑动窗口", 3),
    ],
    # 改写二：D
    2: [(0.70, "step-09.md", "MCP", "JSON-RPC", 4)],
}


@pytest.mark.asyncio
async def test_改写开启时原问题和改写一起召回并去重():
    milvus = FakeMilvus(TABLE)
    embed_inputs: list[list[str]] = []
    rerank_payloads: list[dict] = []

    transport = make_transport(
        rewrite_text="限流怎么实现\n超时怎么配置",
        embed_inputs=embed_inputs,
        rerank_payloads=rerank_payloads,
    )

    async with httpx.AsyncClient(transport=transport) as client:
        await search_docs(
            "限流和超时",
            top_k=2,
            recall=3,
            rewrite=True,
            milvus_client=milvus,
            http_client=client,
        )

    # ① 三条查询**一次**批量向量化，不是三次往返
    assert embed_inputs == [["限流和超时", "限流怎么实现", "超时怎么配置"]]

    # ② 每条查询各召一回
    assert milvus.searches == 3

    # ③ 合并去重：A、B(重复只留一份)、C、D = 4 段
    assert len(rerank_payloads) == 1
    docs = rerank_payloads[0]["documents"]
    assert len(docs) == 4

    # ④ 「只补位、不抢位」：原问题的名次一条都不许动。
    #    这是本模块最重要的不变量 —— 改写是会错的，让它的候选挤到
    #    原问题前面，等于用"可能更差"替换"已经可用"。
    #    （实测代价：混排会让纯向量 hit@3 从 0.90 掉到 0.80）
    assert docs[0].startswith("限流")
    assert docs[1].startswith("超时")

    # ④ 最关键：精排用的是**原问题**，不是改写后的句子
    assert rerank_payloads[0]["query"] == "限流和超时"


@pytest.mark.asyncio
async def test_改写关闭时只有一次召回():
    milvus = FakeMilvus(TABLE)
    embed_inputs: list[list[str]] = []
    rerank_payloads: list[dict] = []

    transport = make_transport(
        rewrite_text="不该被用到", embed_inputs=embed_inputs, rerank_payloads=rerank_payloads
    )

    async with httpx.AsyncClient(transport=transport) as client:
        await search_docs(
            "限流和超时",
            top_k=2,
            recall=3,
            milvus_client=milvus,
            http_client=client,
        )

    assert embed_inputs == [["限流和超时"]]
    assert milvus.searches == 1


@pytest.mark.asyncio
async def test_改写挂了检索照样能出结果():
    """改写是锦上添花：它挂了，用户仍然该拿到基于原问题的结果。"""
    milvus = FakeMilvus(TABLE)
    embed_inputs: list[list[str]] = []
    rerank_payloads: list[dict] = []

    transport = make_transport(
        rewrite_text="",
        embed_inputs=embed_inputs,
        rerank_payloads=rerank_payloads,
        chat_status=500,
    )

    async with httpx.AsyncClient(transport=transport) as client:
        got = await search_docs(
            "限流和超时",
            top_k=2,
            recall=3,
            rewrite=True,
            milvus_client=milvus,
            http_client=client,
        )

    assert embed_inputs == [["限流和超时"]]
    assert len(got) == 2