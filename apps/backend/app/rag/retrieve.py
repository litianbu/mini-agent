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
from app.rag import bm25
from app.rag.embed import embed_texts
from app.rag.rewrite import rewrite_queries
from app.rag.store import Hit, fetch_all, get_client, search

# 召回多少条给 rerank。20 是经验值：
#   太小（如 5）→ 正确答案可能没进来，精排无从下手；
#   太大（如 100）→ rerank 变慢，而且后面那些本来就是噪音。
DEFAULT_RECALL = 20
DEFAULT_TOP_K = 5

# 送给 rerank 的单条文本上限。片段本身最长 600 字左右，
# 加标题也就 700 出头 —— 这里留够余量，只防异常长的片段把请求打爆。
MAX_DOC_CHARS = 1200

# 候选池上限：送进 rerank 的条数上限。
#
# 最坏情况有多少条候选：
#     不开改写、不开 hybrid   20 条（就是 recall）
#     开改写                20 + 20×2 = 60 条
#     两个都开              60 + 20 = 80 条   ← 现在最多
#
# 60 曾经放过一次坑：两个都开时池子截到 60，而 BM25 补进来的 20 段
# 排在最后，会被**整段砍光** —— hybrid 等于白开，日志里还看不出来。
#
# 为什么定 100 而不是更大（实测精排服务耗时，249 段语料）：
#     20 条 0.56s ｜ 40 条 0.35s ｜ 60 条 0.32s ｜ 80 条 0.30s
#     100 条 0.48s ｜ 150 条 1.61s ｜ 200 条 4.55s 且**请求失败**
#
# 也就是说 100 条以内基本不花钱（服务是批处理的，条数不是瓶颈），
# 越过 150 开始明显变慢，200 直接挂掉。100 既覆盖得了最坏情况 80，
# 又离失败线足够远。真要往上加，先重新测一遍这张表。
MAX_POOL = 100

# RRF（Reciprocal Rank Fusion）的平滑常数。
#
# 多条查询合并时**不能直接比分数**：每条查询的向量分是跟各自的向量算的，
# 分数高不代表更相关 —— 这是拿两把刻度不同的尺子量东西。
# 实测代价很直接：按分数硬排，纯向量模式的 hit@3 从 0.90 掉到 0.80。
#
# RRF 只用**名次**，天然免疫这个问题：
#     融合分 = Σ 1 / (K + 该条在这路结果里的名次)
# 一条片段如果在多路里都排前面，融合分自然更高。
# K=60 是论文里的常用值，作用是压低头几名之间的差距，
# 免得"第 1 名和第 2 名"的差异被放大成决定性差异。
RRF_K = 60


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


def _trace(msg: str) -> None:
    """把检索链路的关键节点打到控制台（正常情况下一直开着）。

    和 verbose 的分工：

      verbose  调试用，成堆的细节（load / 过滤条件 / 取前几条 / rerank 送多少）
               只在命令行 `--ask` 时打开
      _trace   平时就开，每次检索 2~4 行摘要，回答"这次走了哪条路"

    为什么用 print 而不是 logging：这个项目的其他部分也用 print，
    统一起见。flush=True 是必须的 —— uvicorn 下 stdout 有缓冲，
    不加 flush 会出现"日志比代码慢好几步"的假象。
    """
    print(f"[RAG] {msg}", flush=True)


async def search_docs(
    query: str,
    *,
    top_k: int = DEFAULT_TOP_K,
    recall: int = DEFAULT_RECALL,
    verbose: bool = False,
    milvus_client=None,
    http_client: httpx.AsyncClient | None = None,
    rewrite: bool = False,
    hybrid: bool | None = None,
) -> list[Retrieved]:
    """检索：问题 →（可选改写）→ 召回 → 合并去重 → 精排 → 结果。

    milvus_client / http_client 两个参数只给测试用（注入假的），
    生产调用不传，函数自己建连接。

    rewrite=True 时先问一次模型，把问题改写成 1~2 条检索友好的查询，
    然后和原问题**一起**去召回 —— 注意不是替换。

    为什么不能替换：改写是会错的。改偏了，原话里那些关键词就丢了，
    检索结果反而更差，而且用户完全看不出发生了什么。
    原问题永远保留，改写只是"多撒一张网"。

    为什么精排仍然用原问题：原问题才是用户的真实意图，
    改写出来的句子只是"找东西的钩子"。用钩子去判"这条能不能回答我的问题"，
    会把排序判偏。

    hybrid=None 时看配置 settings.hybrid_search；传 True/False 可以单次覆盖
    （命令行 --hybrid 和评测脚本就是这么用的）。

    hybrid 和 rewrite 是同一套取舍：新加的一路**只补位、不抢位**，
    保证开启它至少不会变差。实测数字见 docs/step-17.md。
    """
    if not query or not query.strip():
        raise ValueError("query 不能为空")
    if top_k <= 0:
        raise ValueError(f"top_k 不合法：{top_k}")
    if recall <= 0:
        raise ValueError(f"recall 不合法：{recall}")

    # 召回数不能小于要返回的数，否则"精排出 5 条"这种要求根本无从满足
    recall = max(recall, top_k)
    use_hybrid = settings.hybrid_search if hybrid is None else hybrid

    # ① 收集查询：原问题永远在第一位
    queries = [query]
    extra: list[str] = []
    if rewrite:
        extra = await rewrite_queries(
            query,
            max_queries=settings.query_rewrite_max,
            client=http_client,
            verbose=verbose,
        )
        queries.extend(extra)
        # 输入输出分两行打，是为了能一眼对照"改写前长什么样、改写后变成什么"。
        # 合成一行在样本多的时候没法逐条比对。
        _trace(f"改写 输入：{query}")
        if extra:
            _trace(f"改写 输出：{len(extra)} 条 → {extra}")
        else:
            _trace("改写 输出：无（模型判断无需改写，或接口失败）")
    else:
        _trace(f"改写 关（query_rewrite=False）　问题：{query}")

    # ② 一次批量向量化 —— n 条查询只打一次接口。
    #    如果每条各调一次 embed_query，n 条就是 n 次往返；
    #    检索是"用户正在等"的路径，一次往返就是几百毫秒。
    vectors = await embed_texts(queries, client=http_client)
    if verbose:
        print(f"  问题向量化   {len(vectors)} 条查询 × {len(vectors[0])} 维")

    client = milvus_client or get_client()

    # ③ 召回：原问题那一路**优先**，改写只补位。
    #
    #    顺序分两段拼：
    #      第一段 = 原问题的召回结果，保持它自己的名次，一个都不动
    #      第二段 = 只有改写查询才捞到的片段，按 RRF 融合分排序追加在后面
    #
    #    为什么不让它们混排 —— 这里踩过坑，有实测数字：
    #    直接把两路结果按分数混排，单目标问题的 hit@3 从 0.90 掉到 0.80。
    #    原因很朴素：单目标问题上，正确答案原问题已经找到了，
    #    改写多出来的候选唯一的可能作用就是把它往下挤。
    #
    #    「改写只能补位、不能抢位」这条约束，保证开启它**至少不会变差** ——
    #    对检索这种"改坏了没人报错"的环节，这比"可能更好"重要得多。
    primary = search(client, vectors[0], top_k=recall, verbose=verbose)

    ordered: list[Hit] = []
    seen: set[tuple[str, int]] = set()
    for hit in primary:
        key = (hit.source, hit.chunk_index)
        if key not in seen:
            seen.add(key)
            ordered.append(hit)

    extra_count = 0
    if len(vectors) > 1:
        fused: dict[tuple[str, int], float] = {}
        best: dict[tuple[str, int], Hit] = {}

        for vec in vectors[1:]:
            found = search(client, vec, top_k=recall, verbose=verbose)
            for rank, hit in enumerate(found, 1):
                key = (hit.source, hit.chunk_index)
                if key in seen:
                    continue  # 原问题已经有的，不重复进来
                fused[key] = fused.get(key, 0.0) + 1.0 / (RRF_K + rank)
                old = best.get(key)
                if old is None or hit.score > old.score:
                    best[key] = hit

        for key, _ in sorted(fused.items(), key=lambda kv: kv[1], reverse=True):
            ordered.append(best[key])
            seen.add(key)  # 后面 BM25 靠 seen 去重，改写的也要登记
        extra_count = len(fused)

    # ③.5 关键词检索（可选）：BM25 的结果**只补位、不抢位**
    #
    #    为什么不和向量结果混排（实测数字，和改写那次同样的结论）：
    #      RRF 对等融合后，纯向量 hit@3 从 0.80 掉到 0.70 ——
    #      BM25 里"什么/怎么/区别"这类词的噪声把正确片段挤下去了。
    #      精排之后两边都是 0.90，也就是白干。
    #
    #    为什么"补位"更稳：向量那一路的名次一条不动，BM25 只是把
    #    向量完全没召回、但字面命中的片段追加在后面。
    #    这样开启它**至少不会变差** —— 对检索这种"改坏了没人报错"的环节，
    #    这比"可能更好"重要得多（和 query 改写的取舍完全一样）。
    #
    #    代价是 BM25 无法把好片段往前挪。真要提升精确词命中，
    #    该调的是粗筛宽度（recall）和切分策略，不是这一路。
    if use_hybrid:
        rows = fetch_all(client)
        if rows:
            index = bm25.build(
                [f"{r.get('heading', '')}\n{r.get('content', '')}" for r in rows]
            )
            lexical = bm25.search(index, query, k=recall)
            vector_count = len(ordered)

            # 向量已经有的，一律不重复进来（key 相同即同一片段）
            for rank, (i, _score) in enumerate(lexical, 1):
                row = rows[i]
                key = (str(row["source"]), int(row["chunk_index"]))
                if key in seen:
                    continue
                seen.add(key)
                ordered.append(
                    Hit(
                        # 没有向量分，用 0.0 标出来是"只有关键词命中"。
                        # 别拿它当"向量分很低"来解读。
                        score=0.0,
                        source=key[0],
                        heading=str(row.get("heading", "")),
                        content=str(row.get("content", "")),
                        chunk_index=key[1],
                    )
                )

            _trace(
                f"关键词 开：向量 {vector_count} 段 + BM25 补位 "
                f"{len(ordered) - vector_count} 段 → 候选 {len(ordered)} 段"
            )
        else:
            _trace("关键词 关：库里没有片段，跳过 BM25")

    hits = ordered[:MAX_POOL]
    if len(ordered) > MAX_POOL:
        # 截断必须留痕：曾经因为静默截断，BM25 补的候选被全部砍掉
        # 而日志上完全看不出来（见 MAX_POOL 的注释）。
        _trace(f"候选池 截断 {len(ordered)} → {MAX_POOL} 段（超上限 {len(ordered) - MAX_POOL} 段）")

    if len(queries) > 1:
        _trace(
            f"候选池 原问题 {len(primary)} 段 + 改写补充 {extra_count} 段"
            f" → 取前 {len(hits)} 段（MAX_POOL={MAX_POOL}）"
        )
        if verbose:
            print(
                f"  合并        原问题 {len(primary)} 段 + 改写补充 {extra_count} 段"
                f" → 取前 {len(hits)} 段"
            )

    def _finish(rows: list[Retrieved], why: str) -> list[Retrieved]:
        """收尾：打一行结果摘要再返回。

        统一在这里打，是因为返回点有四个（空 / 候选不足 / 没配精排 / 成功）。
        分散着打，很容易漏掉某个分支 —— 而漏掉的那条恰恰是出问题的那条。
        """
        if rows:
            listed = " / ".join(f"{r.source}#{r.chunk_index}" for r in rows)
            _trace(f"返回 {len(rows)} 条（{why}）：{listed}")
        else:
            _trace(f"返回 0 条（{why}）")
        return rows

    if not hits:
        if verbose:
            print("  没有召回任何片段 —— 库里可能是空的，先跑 --rebuild")
        return _finish([], "没召回任何片段，库可能是空的")

    # 候选还没 top_k 多，精排没有选择余地，跳过（省一次网络调用）
    if len(hits) <= top_k:
        if verbose:
            print(f"  候选 {len(hits)} 条 ≤ top_k {top_k}，跳过 rerank")
        return _finish(
            [_as_retrieved(h, h.score, reranked=False) for h in hits],
            "候选不超过 top_k，未精排",
        )

    if not settings.rerank_model:
        if verbose:
            print("  rerank_model 未配置，跳过 rerank（纯向量顺序）")
        return _finish(
            [_as_retrieved(h, h.score, reranked=False) for h in hits[:top_k]],
            "未配置精排模型，用向量顺序",
        )

    if verbose:
        print(f"    rerank      送 {len(hits)} 条 → 取前 {top_k} 条")

    reranked = await _rerank(query, hits, top_k=top_k, verbose=verbose, client=http_client)
    if reranked is None:
        # 降级：保持向量顺序，但把分数字段标清楚，别让人误以为是精排结果
        return _finish(
            [_as_retrieved(h, h.score, reranked=False) for h in hits[:top_k]],
            "精排失败，降级向量顺序",
        )

    if verbose:
        print(f"    rerank      成功，前 {len(reranked)} 条已重排")
    return _finish(reranked, "精排成功")