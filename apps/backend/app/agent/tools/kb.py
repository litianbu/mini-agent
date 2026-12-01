"""search_docs 工具：让 agent 翻自己的笔记。

为什么这和 grep 是两个工具，不能合并：
    grep 是"我大概知道在哪，按字面找"；
    search_docs 是"我不知道在哪，按意思找"。

    问「我的 agent 怎么防止无限循环」—— 这句话里没有 MAX_ROUNDS、
    没有 round，grep 一个词都匹配不上；但向量检索能找到讲同一件事的段落。
    反过来，问「MAX_ROUNDS 定义在哪」时 grep 是秒杀，检索反而可能漏。
    两个工具解决的是不同问题，所以都在。

返回格式是 RAG 的常规做法：**前几条给完整正文，后面的只给标题**。
    正文给全：模型答得准，而且能直接引用原文。
    但 token 是有限资源：5 条 × 600 字 ≈ 3k token 已经够撑一屏，
    再往后堆只会挤掉对话历史。
    超出部分给标题是为了让模型知道"还有这些"，需要时可以用 read_file 去读。
"""

from __future__ import annotations

from typing import Any

from ...core.config import settings
from ...rag.retrieve import Retrieved, search_docs
from .base import Tool

# 默认返回几条。5 条 ≈ 3k token，是"够用且不挤爆上下文"的平衡点。
DEFAULT_TOP_K = 5

# 硬上限：模型偶尔会要 50 条。给多了既慢又没必要 ——
# 真相关的通常就在前几条，后面全是噪音。
MAX_TOP_K = 10

# 单条正文上限。片段本身约 600 字，这里只是兜底防异常长片段。
CONTENT_CHARS = 600

# 前几条带完整正文。超过这个数量的，只给标题。
FULL_TEXT_LIMIT = 5


def _format(hits: list[Retrieved]) -> str:
    """把检索结果排成模型好读的样子。

    每条都带"出处 = 文件名 · 章节"。
    没有出处的资料，模型只能说"根据资料"，用户没法核对 —— 等于没查。
    """
    if not hits:
        return (
            "知识库里没有找到相关片段。\n"
            "可以换个说法再试一次（比如把问题写得更具体）；"
            "如果多次都为空，说明库里没有这批资料，别反复试。"
        )

    lines: list[str] = []
    for i, hit in enumerate(hits, 1):
        lines.append(f"[{i}] {hit.source} · {hit.heading}")
        if i <= FULL_TEXT_LIMIT:
            body = hit.content.strip().replace("\n\n", "\n")
            if len(body) > CONTENT_CHARS:
                body = body[:CONTENT_CHARS] + "…"
            lines.append(body)
        else:
            lines.append("（正文略，需要时用 read_file 打开这份文档）")
        lines.append("")

    lines.append("引用这些内容时，请注明出处（文件名 + 章节名）。")
    return "\n".join(lines)


async def run_search_docs(args: dict[str, Any]) -> str:
    """执行检索。

    这里刻意把错误吃成一句人话，而不是抛出去：
    抛出去模型看到的是 ValueError/ConnectionError，它多半会重试 ——
    而库连不上时重试只会把回合数耗光。
    """
    query = str(args.get("query", "")).strip()
    if not query:
        return "错误：query 不能为空，请给出要检索的问题。"

    try:
        top_k = int(args.get("top_k", DEFAULT_TOP_K))
    except (TypeError, ValueError):
        top_k = DEFAULT_TOP_K
    top_k = max(1, min(top_k, MAX_TOP_K))

    # 工具层的边界日志：一行说明"模型这次传了什么"。
    # 存在的意义是能和 [RAG] 那几行对上号 —— 没有这一行，
    # 终端里只能看到检索细节，看不出这是 agent 第几轮、用什么问法触发的。
    print(f"[工具] search_docs 被调用　query={query!r}　top_k={top_k}", flush=True)

    try:
        hits = await search_docs(query, top_k=top_k, rewrite=settings.query_rewrite)
    except Exception as exc:  # noqa: BLE001 - 任何失败都要变成"可用的一句话"
        # ⚠️ 必须以「错误：」开头。loop.py 是靠这个前缀判断调用成败的：
        #   ok = not output.startswith(("错误：", "工具执行出错：", "拒绝执行："))
        # 少了这个前缀，界面上会把"库连不上"渲染成一次**成功**的工具调用，
        # 绿色卡片里装着错误信息 —— 用户会以为查到了东西。
        return (
            f"错误：知识库暂时不可用（{exc.__class__.__name__}: {exc}）。"
            "不要重试这个工具。改用 grep/read_file，"
            "或者直接根据你已有的信息回答，并说明这次没能查到资料。"
        )

    return _format(hits)


SEARCH_DOCS = Tool(
    name="search_docs",
    description=(
        "在本项目的技术笔记（docs/ 下的历史文档）里做语义检索。"
        "当用户问『这个项目是怎么做的/为什么这么设计/某功能在哪实现的』这类"
        "**概念性问题**时，先用它找依据，再回答。"
        "它按意思找，不要求你记得原文用词；"
        "如果你已经知道确切的函数名/变量名想按字面找，用 grep 更准。"
        "返回结果带出处（文件名 + 章节），回答时请一并给出。"
    ),
    parameters={
        "type": "object",
        "properties": {
            "query": {
                "type": "string",
                "description": "要检索的问题，用自然语言完整描述，不要只给一个关键词",
            },
            "top_k": {
                "type": "integer",
                "description": f"返回几条（默认 {DEFAULT_TOP_K}，最多 {MAX_TOP_K}）",
            },
        },
        "required": ["query"],
    },
    run=run_search_docs,
)