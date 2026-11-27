"""检索层：把用户的问题，变成"能拿来回答的原料"。

为什么不直接在 store.search 上包一层返回：
  store.search 只做一件事 —— 找向量最近的 N 条。它不懂什么叫"相关"。
  向量近邻有三个天然弱点，全都不是 bug，是这个方法的物理性质：

    1. 词面幻觉：问题里出现 MAX_ROUNDS，step-03 和 step-07 都提到它，
       分数接近 —— 但只有一篇在讲"工具循环"，另一篇在讲"成本"。
    2. 长片段被稀释：600 字的片段里只有一句在回答，向量是整段的平均，
       那一句的信号被其他五句冲淡了。
    3. 语义漂移：同义改写能救回"问法和原文不一样"的情况，
       但也会把"看起来很沾边"的拉上来。

  rerank 模型是 cross-encoder：它把 query 和**每一条候选一起**读一遍，
  判断"这条到底能不能回答这个问题"。比向量准得多，但贵得多
  （每条都要一次前向），所以只喂给它 20 条。

行业里这套动作有固定叫法，两段要分开看：

    问题 --embed--> 向量 --向量库--> 召回 recall 条 --rerank--> 精排 top_k 条
                                    └── 管"有没有进来" ──┘  └─ 管"排得对不对" ─┘

  分开的意义：两者的失败模式完全不同。
    召回不足 → 正确答案根本没进候选，rerank 再好也救不回来；
    精排不准 → 正确答案就在候选里，但排到了第 8 位。
  评测时这两个数要分别看，否则会一直调错地方。
"""

from __future__ import annotations

from dataclasses import dataclass

import httpx

from app.core.config import settings
from app.rag.embed import embed_query
from app.rag.store import Hit, get_client, search

# 召回多少条给 rerank。20 是经验值：
#   太小（如 5）→ 正确答案可能没进来，精排无从下手；
#   太大（如 100）→ rerank 变慢，而且后面那些本来就是噪音。
DEFAULT_RECALL = 20
DEFAULT_TOP_K = 5

# 送给 rerank 的单条文本上限。片段本身最长 600 字左右，
# 加标题也就 700 出头 —— 这里留够余量，只防异常长的片段把请求打爆。
MAX_DOC_CHARS = 1200


@dataclass
class Retrieved:
    """一条检索结果。

    为什么带两个分数：
      score 是"最终排序依据"（做过 rerank 就是 rerank 分，否则是向量分）；
      vector_score 永远保留向量分，用来对比"重排前后变了多少"。
      调试时最有用的一句话就是"这条向量排第 12，rerank 后进前 3"。
    """

    score: float
    vector_score: float
    source: str
    heading: str
    content: str
    chunk_index: int
    reranked: bool = False

    def __str__(self) -> str:
        how = "rerank" if self.reranked else "vector"
        return (
            f"{self.score:.4f} ({how})  {self.source} #{self.chunk_index}  "
            f"{self.heading[:36]}"
        )


def _as_retrieved(hit: Hit, score: float, *, reranked: bool) -> Retrieved:
    return Retrieved(
        score=score,
        vector_score=hit.score,
        source=hit.source,
        heading=hit.heading,
        content=hit.content,
        chunk_index=hit.chunk_index,
        reranked=reranked,
    )


def _doc_text(hit: Hit) -> str:
    """送给 rerank 的文本。

    带上 heading 而不是只送 content：
    heading 是"标题路径"，比如「上下文管理 > 为什么不做摘要」。
    单独一段正文常常看不出在讲什么，加上路径之后 rerank 才有判断依据。
    """
    text = f"{hit.heading}\n{hit.content}" if hit.heading else hit.content
    return text[:MAX_DOC_CHARS]


def _parse_rerank(data: dict) -> list[tuple[int, float]]:
    """解析 rerank 响应成 [(候选下标, 分数)]。

    兼容两种常见字段名：relevance_score（BGE/Jina 系）和 score（部分网关）。
    解析失败的条目直接跳过 —— 一条坏数据不该让整次检索失败。
    """
    raw = data.get("results") or data.get("data") or []
    out: list[tuple[int, float]] = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        try:
            idx = int(item.get("index", -1))
            score = float(item.get("relevance_score", item.get("score", 0.0)))
        except (TypeError, ValueError):
            continue
        out.append((idx, score))
    return out


async def _rerank(
    query: str,
    hits: list[Hit],
    *,
    top_k: int,
    verbose: bool = False,
    client: httpx.AsyncClient | None = None,
) -> list[Retrieved] | None:
    """调用 rerank 接口精排。

    返回 None 表示"这次精排没做成"（网络/接口/格式问题），
    由调用方决定降级策略 —— 这里不抛异常。

    为什么不抛：检索是回答链路的第一环，这一环因为"外部服务抽风"整个失败，
    用户看到的是"AI 什么都不会"，而不是"精排暂时不可用"。
    降级到向量顺序，答案会差一点，但仍然能用。
    """
    url = f"{settings.embedding_api_base.rstrip('/')}/rerank"
    payload = {
        "model": settings.rerank_model,
        "query": query,
        "documents": [_doc_text(h) for h in hits],
        "top_n": top_k,
    }
    headers = {
        "Authorization": f"Bearer {settings.embedding_api_key}",
        "Content-Type": "application/json",
    }

    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=httpx.Timeout(settings.rerank_timeout))

    try:
        resp = await client.post(url, json=payload, headers=headers)
        resp.raise_for_status()
        pairs = _parse_rerank(resp.json())
    except Exception as exc:  # noqa: BLE001 - 任何失败都走降级，不打挂链路
        if verbose:
            print(f"    rerank      失败（{type(exc).__name__}: {exc}）→ 降级为向量顺序")
        return None
    finally:
        if own:
            await client.aclose()

    if not pairs:
        if verbose:
            print("    rerank      返回空结果 → 降级为向量顺序")
        return None

    ranked: list[Retrieved] = []
    for idx, score in pairs:
        # 防线：接口返回的下标必须能对上候选列表，否则宁可用向量顺序
        if 0 <= idx < len(hits):
            ranked.append(_as_retrieved(hits[idx], score, reranked=True))

    if not ranked:
        return None

    ranked.sort(key=lambda r: r.score, reverse=True)
    return ranked[:top_k]


async def search_docs(
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
    recall: int = DEFAULT_RECALL,
    verbose: bool = False,
    milvus_client=None,
    http_client: httpx.AsyncClient | None = None,
) -> list[Retrieved]:
    """检索：问题 → 召回 → 精排 → 结果。

    milvus_client / http_client 两个参数只给测试用（注入假的），
    生产调用不传，函数自己建连接。
    """
    if not query or not query.strip():
        raise ValueError("query 不能为空")
    if top_k <= 0:
        raise ValueError(f"top_k 不合法：{top_k}")
    if recall <= 0:
        raise ValueError(f"recall 不合法：{recall}")

    # 召回数不能小于要返回的数，否则"精排出 5 条"这种要求根本无从满足
    recall = max(recall, top_k)

    vector = await embed_query(query, client=http_client)
    if verbose:
        print(f"  问题向量化   {len(vector)} 维")

    client = milvus_client or get_client()
    hits = search(client, vector, top_k=recall, verbose=verbose)
    if not hits:
        if verbose:
            print("  没有召回任何片段 —— 库里可能是空的，先跑 --rebuild")
        return []

    # 候选还没 top_k 多，精排没有选择余地，跳过（省一次网络调用）
    if len(hits) <= top_k:
        if verbose:
            print(f"  候选 {len(hits)} 条 ≤ top_k {top_k}，跳过 rerank")
        return [_as_retrieved(h, h.score, reranked=False) for h in hits]

    if not settings.rerank_model:
        if verbose:
            print("  rerank_model 未配置，跳过 rerank（纯向量顺序）")
        return [_as_retrieved(h, h.score, reranked=False) for h in hits[:top_k]]

    if verbose:
        print(f"    rerank      送 {len(hits)} 条 → 取前 {top_k} 条")

    reranked = await _rerank(query, hits, top_k=top_k, verbose=verbose, client=http_client)
    if reranked is None:
        # 降级：保持向量顺序，但把分数字段标清楚，别让人误以为是精排结果
        return [_as_retrieved(h, h.score, reranked=False) for h in hits[:top_k]]

    if verbose:
        print(f"    rerank      成功，前 {len(reranked)} 条已重排")
    return reranked