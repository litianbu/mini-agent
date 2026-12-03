"""BM25 关键词检索的测试（S13-2）。

全部离线：BM25 是纯算术，不碰网络也不碰 Milvus。
最后一条测的是"接进检索链路后还对不对"，用假的 client / 假向量。
"""

from __future__ import annotations

import pytest

from app.rag import bm25
from app.rag.bm25 import build, search, tokenize

# ── 切词 ──────────────────────────────────────────────


def test_中文按二元组切() -> None:
    """中文不加分词库，用二元组："上下文裁剪" → 上下/下文/文裁/裁剪。

    这样"裁剪"正好是一个二元组，所以用"裁剪"能搜到"上下文裁剪"。
    """
    assert tokenize("上下文裁剪") == ["上下", "下文", "文裁", "裁剪"]


def test_单个汉字单独成词() -> None:
    """长度 1 的汉字段要保留成一个 token，不能吞掉。"""
    assert tokenize("桶") == ["桶"]


def test_英文标识符保持整词并转小写() -> None:
    """MAX_POOL / search_docs / step-07.md 不能被拆开，否则标识符就搜不到了。"""
    assert tokenize("MAX_POOL") == ["max_pool"]
    assert tokenize("search_docs") == ["search_docs"]
    assert "step-07.md" in tokenize("看 step-07.md 这一节")


def test_标点不产生词() -> None:
    assert tokenize("，。！？") == []


# ── 建索引 ────────────────────────────────────────────


def test_df_数的是篇数不是次数() -> None:
    """一个词在一篇里出现 5 次，df 只能算 1 —— 否则常见词会被反复加权。"""
    index = build(["裁剪 裁剪 裁剪 裁剪", "别的内容"])
    assert index.df["裁剪"] == 1
    assert index.tf[0]["裁剪"] == 4


def test_avgdl_是所有文档的平均词数() -> None:
    index = build(["裁剪 裁剪", "裁剪 裁剪 裁剪 裁剪"])
    assert index.avgdl == pytest.approx(3.0)


def test_空语料不崩() -> None:
    index = build([])
    assert index.n == 0
    assert search(index, "裁剪") == []


# ── 打分 ──────────────────────────────────────────────


def test_稀有词比常见词分高() -> None:
    """IDF 的核心作用：越稀有越值钱。"""
    index = build(["max_pool 很稀有", "通用的词 通用的词", "通用的词 别的内容"])
    assert index.idf("max_pool") > index.idf("通用")


def test_词频饱和_出现十次不到十倍分() -> None:
    """BM25 和朴素 TF 的关键区别：词频是饱和的，刷词没用。"""
    one = build(["裁剪", "别的内容", "别的内容"])
    many = build(["裁剪 裁剪 裁剪 裁剪 裁剪 裁剪", "别的内容", "别的内容"])
    s1 = bm25.score(one, "裁剪", 0)
    s6 = bm25.score(many, "裁剪", 0)
    assert s1 > 0 and s6 < s1 * 6, "出现 6 次不该拿到 6 倍分"


def test_长文档被惩罚() -> None:
    """同样的词，短文档分更高（长度归一化）。"""
    short = build(["裁剪 很短", "填充 内容 若干 词"])
    long_ = build(["裁剪 " + "填充 " * 40, "填充 内容 若干 词"])
    assert bm25.score(short, "裁剪", 0) > bm25.score(long_, "裁剪", 0)


def test_完全不命中就是零分() -> None:
    index = build(["裁剪相关的内容", "另一篇"])
    assert bm25.score(index, "完全无关词", 1) == 0.0


# ── 过滤 ──────────────────────────────────────────────


def test_单字汉字过滤() -> None:
    """"MAX_POOL 和 top_k" 里的"和"不参与打分。

    实测它给了一个讲流式输出的段落 +2.48 分，纯噪声。
    """
    index = build(["和", "别的内容"])
    assert index.is_stopword("和") is True


def test_疑问词过滤() -> None:
    """问句里用来"问"的词，不是用来"找"的词。"""
    index = build(["怎么", "什么", "裁剪"])
    assert index.is_stopword("怎么") is True
    assert index.is_stopword("什么") is True
    assert index.is_stopword("裁剪") is False


def test_高频词按比例过滤() -> None:
    """出现在超过 20% 文档里的词不算分。

    要凑够 MIN_DOCS_FOR_DF_RULE 条，"占比"才有统计意义：
    25 段里 20 段 = 80% → 过滤；25 段里 1 段 = 4% → 保留。
    """
    # 注意：中文长词会被切二元组，所以这里用两个字的词（正好一个 token）
    index = build(["常见"] * 20 + ["稀有"] * 5)
    assert index.is_stopword("常见") is True, "20/25 = 80% 的文档都有，不算分"
    assert index.is_stopword("稀有") is False, "5/25 = 20%，是有效信号"


def test_内容词不会被误杀() -> None:
    """像"区别"这种看着像虚词的词，实际很稀有，必须留着。"""
    index = build(["区别", "裁剪", "向量", "别的"])
    assert index.is_stopword("区别") is False


# ── 排序 ──────────────────────────────────────────────


def test_搜索按分降序且只返回命中的() -> None:
    index = build(
        [
            "max_pool top_k 候选池上限",
            "完全无关的内容在这里",
            "top_k 只是提了一次",
        ]
    )
    got = search(index, "max_pool top_k", k=5)
    assert [i for i, _ in got][0] == 0, "两个词都命中的那篇排第一"
    assert 1 not in [i for i, _ in got], "一个词都没命中的不该进榜"
    assert all(s > 0 for _, s in got)


def test_k_限制条数() -> None:
    index = build(["top_k", "top_k", "top_k"])
    assert len(search(index, "top_k", k=2)) == 2


def test_查询里的重复词不重复加分() -> None:
    index = build(["裁剪 内容", "别的"])
    once = bm25.score(index, "裁剪", 0)
    twice = bm25.score(index, "裁剪 裁剪", 0)
    assert once == pytest.approx(twice)

# ── 接进检索链路 ──────────────────────────────────────


@pytest.mark.asyncio
async def test_hybrid_把只由关键词命中的片段补进候选池(monkeypatch) -> None:
    """向量没召回、但 BM25 命中的片段，必须出现在最终结果里。

    这条钉的是"两路都要进候选池"这个契约 ——
    如果融合时只遍历了其中一路，另一路等于白算。
    """
    from app.core.config import settings
    from app.rag import retrieve as R
    from app.rag.store import Hit

    async def fake_embed(texts, **kwargs):
        return [[0.0] * 8 for _ in texts]

    monkeypatch.setattr(R, "embed_texts", fake_embed)
    monkeypatch.setattr(
        R,
        "search",
        lambda *a, **k: [
            Hit(score=0.9, source="a.md", heading="甲", content="向量命中的内容", chunk_index=0)
        ],
    )
    monkeypatch.setattr(
        R,
        "fetch_all",
        lambda client, **k: [
            {"source": "a.md", "heading": "甲", "content": "向量命中的内容", "chunk_index": 0},
            {
                "source": "b.md",
                "heading": "乙",
                "content": "zzz_unique_token 只有关键词能搜到这一段",
                "chunk_index": 3,
            },
        ],
    )
    monkeypatch.setattr(settings, "rerank_model", "")  # 不精排，避免网络

    got = await R.search_docs("zzz_unique_token", top_k=5, hybrid=True, milvus_client=object())

    assert {r.source for r in got} == {"a.md", "b.md"}, "两路的命中都要在"


@pytest.mark.asyncio
async def test_hybrid_关闭时不去拉全库(monkeypatch) -> None:
    """hybrid=False 时不该发生 fetch_all（那是一次全表查询，不便宜）。"""
    from app.core.config import settings
    from app.rag import retrieve as R
    from app.rag.store import Hit

    async def fake_embed(texts, **kwargs):
        return [[0.0] * 8 for _ in texts]

    called = {"n": 0}

    def boom(*a, **k):
        called["n"] += 1
        return []

    monkeypatch.setattr(R, "embed_texts", fake_embed)
    monkeypatch.setattr(
        R,
        "search",
        lambda *a, **k: [
            Hit(score=0.9, source="a.md", heading="甲", content="内容", chunk_index=0)
        ],
    )
    monkeypatch.setattr(R, "fetch_all", boom)
    monkeypatch.setattr(settings, "rerank_model", "")

    await R.search_docs("裁剪", top_k=3, hybrid=False, milvus_client=object())
    assert called["n"] == 0
