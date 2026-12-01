"""query 改写：把用户的问题，改写成更适合向量检索的查询。

## 为什么要做这一步

向量检索干的事是"拿问题的向量，去找最近的段落"。它有两个软肋：

1. **问法差太远**：用户说「这玩意儿咋整的」，笔记里写的是
   「上下文裁剪的实现」。词面完全不同，向量再强也可能够不着。
2. **一次问多件事**：用户一句话问三件事，向量只能表示一个"平均意图"，
   召回出来的段落往往是三件事的混合，一件都不完整。

改写就是让模型先把问题"翻译"成检索友好的说法。

## 和"模型自己写 tool 参数"有什么区别

区别在于**谁做、什么时候做**：

    隐式改写：模型决定调 search_docs 时，自己写好的 query 参数。
             免费、天然带对话上下文（能还原"它"指的是什么）。

    显式改写（本模块）：检索层内部再问一次模型。
             多花一次调用，但能做隐式做不到的事 ——
             把一句话拆成多条查询，分别去召回。

所以本模块的定位是**补充**，不是替代：
最有用的是"一个问题里藏了好几件事"的情况。

## 为什么输出多条而不是一条

只给一条改写的话，风险很大：改写偏了，原问题里的关键词就丢了，
检索反而更差。业界常见的做法是**原问题 + 改写 一起召回**，
再把结果合并去重 —— 这叫 multi-query 检索。

所以这个函数只返回"额外的查询"，原问题由调用方自己保留。
"""

from __future__ import annotations

import re

import httpx

from app.core.config import settings

# 输出长度上限。
#
# ⚠️ 这里踩过坑：一开始设成 200，结果全部改写请求都返回空 content。
# 原因是模型是**推理模型**，会先花 token 写 reasoning_content（思考过程），
# 200 个 token 全被思考吃掉，正文一个字都没写出来，
# finish_reason 是 "length"，content 是 None。
#
# 而且这个失败是**静默**的：本模块设计成"失败就返回空列表"，
# 于是检索一切正常、只是改写永远不生效 —— 不报错、不告警。
# 后来是拿真实的五句话问它，发现五句都没产出，才查出来的。
#
# 结论：给推理模型留足预算。1500 是"改写只需要两行"的合理上限。
MAX_TOKENS = 1500

# 行首的"装饰"：列表符号 + 各种编号。
# 模型很爱加这些，而且中文编号（一、二、）和英文编号（1. 2)）混着来，
# 只用 startswith 判断会漏 —— 漏掉的那条会带着"一、"一起送去检索。
PREFIX = re.compile(
    r"""^(
        [-*•·]                       # 列表符号
      | \(?\d+[.、)）:：]            # 1.  1、  1)  （1）
      | （\d+）                      # （1）
      | [一二三四五六七八九十]+[.、)）:]  # 一、  二.
    )\s*""",
    re.VERBOSE,
)

PROMPT = """你在帮一个向量检索系统改写查询。语料是一个技术项目的开发笔记。

把下面的问题改写成 1~2 条更适合检索的查询。规则：

1. 只输出查询本身，一行一条。不要编号、不要解释、不要引号。
2. 保留原问题里的专有名词（文件名、函数名、缩写、数字），一个都不要丢。
3. 不要加"实现方式 / 原理 / 详细介绍"这类泛词。
   这类词会把检索拉向恰好写了这几个词、但内容不相干的文档。
4. 把省略的对象补全（"它" → 具体组件名），但不要换掉原有的说法。
5. 问题里有多个互相独立的子问题时，拆成多条；否则只输出 1 条。
6. 原问题已经很具体时，直接输出原话。

用户问题：{question}"""


def _clean(raw: str, *, question: str, max_queries: int) -> list[str]:
    """把模型输出收拾成干净的查询列表。

    模型很爱加东西：编号、"改写后："、引号、解释性的一整段。
    这里只做机械清理，不做语义判断 —— 清理规则越复杂，
    出问题的时候越难查。
    """
    out: list[str] = []
    seen = {question.strip().lower()}

    for line in raw.splitlines():
        q = line.strip()
        if not q:
            continue

        # 去掉行首的列表符号和编号（可能叠了不止一层，比如 "- 1. xxx"）
        for _ in range(3):
            stripped = PREFIX.sub("", q, count=1)
            if stripped == q:
                break
            q = stripped.strip()

        # 去掉包裹的引号
        q = q.strip("\"'“”‘’「」")
        if not q:
            continue

        # 和原问题一样的不要（那等于没改写）
        key = q.lower()
        if key in seen:
            continue
        seen.add(key)
        out.append(q)

        if len(out) >= max_queries:
            break

    return out


async def rewrite_queries(
    question: str,
    *,
    max_queries: int = 2,
    client: httpx.AsyncClient | None = None,
    verbose: bool = False,
) -> list[str]:
    """返回 1~max_queries 条**额外**的检索查询（不含原问题）。

    任何失败都返回空列表 —— 调用方拿到空列表就只用原问题检索。
    **这个方法永远不该让检索失败**：改写是锦上添花，
    不能因为它挂了，用户连"搜都搜不了"。
    """
    question = (question or "").strip()
    if not question or max_queries <= 0:
        return []

    payload = {
        "model": settings.llm_model,
        "messages": [{"role": "user", "content": PROMPT.format(question=question)}],
        "temperature": 0,  # 改写要稳定，同样的问法每次改出来该差不多
        "max_tokens": MAX_TOKENS,
        "stream": False,
    }
    headers = {
        "Authorization": f"Bearer {settings.api_key}",
        "Content-Type": "application/json",
    }

    own = client is None
    if own:
        client = httpx.AsyncClient(timeout=httpx.Timeout(settings.rewrite_timeout))

    try:
        resp = await client.post(
            f"{settings.llm_base_url.rstrip('/')}/chat/completions",
            json=payload,
            headers=headers,
        )
        resp.raise_for_status()
        data = resp.json()
        choice = data["choices"][0]
        raw = choice["message"].get("content") or ""

        # 被截断时 content 可能是空的（思考过程把预算吃完了）。
        # 这种情况必须留下痕迹 —— 否则表现就是"改写永远不生效"，
        # 但没人知道为什么。
        if not raw.strip() and choice.get("finish_reason") == "length" and verbose:
            print("    改写        输出被截断（finish_reason=length）→ 调大 MAX_TOKENS")
    except Exception as exc:  # noqa: BLE001 - 任何失败都不该打断检索
        if verbose:
            print(f"    改写        失败（{type(exc).__name__}: {exc}）→ 只用原问题")
        return []
    finally:
        if own:
            await client.aclose()

    queries = _clean(raw, question=question, max_queries=max_queries)
    if verbose:
        if queries:
            print(f"    改写        {len(queries)} 条")
            for q in queries:
                print(f"                · {q}")
        else:
            print("    改写        没有产出新查询 → 只用原问题")
    return queries