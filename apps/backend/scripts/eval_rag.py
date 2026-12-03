#!/usr/bin/env python
"""RAG 评测：把"检索准不准"变成一个数字。

为什么必须做这个：
  改切分参数、换向量模型、加精排，任何一项都可能让检索变好或者变坏 ——
  但肉眼看不出来。今天我们已经三次"觉得应该命中某篇"，实际命中了别处。
  10 道题的命中率不是学术指标，它回答的是一个非常具体的问题：
  **这次改动到底有没有用。**

两个指标：
  hit@3   前 3 条里有没有一条能回答问题（0/1，取平均）
  MRR     第一条正确答案排第几（1/排名 取平均：第 1 名得 1.0，第 3 名得 0.33）

为什么同时看两个：
  hit@3 只看"在不在"，MRR 还看"排得靠不靠前"。只报 hit@3 会掩盖
  "勉强挤进第 3 名"这种脆弱情况；只报 MRR 又看不出"压根没进来"。

两种模式各跑一遍，才能回答"精排值不值"：
  向量   只用相似度（相当于 --search）
  精排   召回 20 条再精排（相当于 --ask）

判定标准是**内容**不是文件名：
  每条题目给一组 must 关键词，命中条目的标题+正文里必须全都出现。
  为什么不用"来源文件名对不对"：同一篇文档里常有多个章节，
  文件名对了但片段是另一节，那是假命中。
"""

from __future__ import annotations

import argparse
import asyncio
import json
import time
from pathlib import Path

from app.core.config import settings
from app.rag.retrieve import search_docs

QA_PATH = Path(__file__).resolve().parent.parent / "tests" / "eval" / "qa_set.json"


def load_qa(path: Path) -> list[dict]:
    items = json.loads(path.read_text(encoding="utf-8"))
    for i, item in enumerate(items, 1):
        if not item.get("q") or not item.get("must"):
            raise SystemExit(f"第 {i} 条缺 q 或 must：{item}")
    return items


def judge(hits, must: list[str]) -> int | None:
    """返回第一道"能回答问题"的命中排第几（1 起），没有则 None。"""
    for rank, hit in enumerate(hits, 1):
        text = f"{hit.heading}\n{hit.content}"
        if all(word in text for word in must):
            return rank
    return None


async def run_round(
    items: list[dict],
    *,
    top_k: int,
    recall: int,
    label: str,
    rewrite: bool = False,
    hybrid: bool = False,
) -> list[dict]:
    """跑一轮，返回每题的结果。"""
    results: list[dict] = []
    t0 = time.perf_counter()
    for item in items:
        hits = await search_docs(
            item["q"], top_k=top_k, recall=recall, rewrite=rewrite, hybrid=hybrid or None
        )
        rank = judge(hits, item["must"])
        top1 = hits[0].source if hits else "（空）"
        results.append({"rank": rank, "top1": top1, "item": item})
        mark = "✓" if rank else "✗"
        where = f"第 {rank} 名" if rank else "未命中"
        print(f"  {mark} {where:8s} {item['q'][:30]:32s} 首位={top1:22s} 期望={item['source']}")
    print(f"  {label} 用时 {time.perf_counter() - t0:.1f}s\n")
    return results


def metrics(results: list[dict], *, top_k: int) -> tuple[float, float]:
    n = len(results)
    hit = sum(1 for r in results if r["rank"] and r["rank"] <= top_k) / n
    mrr = sum(1.0 / r["rank"] if r["rank"] else 0.0 for r in results) / n
    return hit, mrr


async def main() -> int:
    parser = argparse.ArgumentParser(description="RAG 检索评测")
    parser.add_argument("--top-k", type=int, default=3, help="取前几条判命中（默认 3）")
    parser.add_argument("--recall", type=int, default=20, help="召回多少条再精排")
    parser.add_argument("--qa", type=Path, default=QA_PATH, help="评测集路径")
    parser.add_argument("--no-rerank", action="store_true", help="只跑向量模式")
    parser.add_argument(
        "--rewrite", action="store_true", help="开启 query 改写（多查询召回）"
    )
    parser.add_argument(
        "--hybrid", action="store_true", help="开启关键词检索（BM25 + 向量 RRF 融合）"
    )
    args = parser.parse_args()

    items = load_qa(args.qa)
    model = settings.rerank_model
    print(f"评测集 {len(items)} 题   top_k={args.top_k}   recall={args.recall}")
    print(
        f"精排模型 {model or '（未配置）'}   "
        f"query 改写 {'开' if args.rewrite else '关'}   "
        f"关键词检索 {'开' if args.hybrid else '关'}\n"
    )

    print("── 模式 A：纯向量（不精排）" + "─" * 20)
    settings.rerank_model = ""
    plain = await run_round(
        items,
        top_k=args.top_k,
        recall=args.recall,
        label="纯向量",
        rewrite=args.rewrite,
        hybrid=args.hybrid,
    )
    hit_a, mrr_a = metrics(plain, top_k=args.top_k)

    if args.no_rerank or not model:
        print(f"结果： hit@{args.top_k}={hit_a:.2f}   MRR={mrr_a:.3f}")
        return 0

    print("── 模式 B：召回 + 精排" + "─" * 22)
    settings.rerank_model = model
    reranked = await run_round(
        items,
        top_k=args.top_k,
        recall=args.recall,
        label="精排",
        rewrite=args.rewrite,
        hybrid=args.hybrid,
    )
    hit_b, mrr_b = metrics(reranked, top_k=args.top_k)

    print("── 对比 " + "─" * 33)
    print(f"            hit@{args.top_k}   MRR")
    print(f"  纯向量      {hit_a:.2f}      {mrr_a:.3f}")
    print(f"  精排        {hit_b:.2f}      {mrr_b:.3f}")
    print(f"  变化       {hit_b - hit_a:+.2f}     {mrr_b - mrr_a:+.3f}")

    # 精排把某题弄丢/弄丢又救回来时，逐条指出来 —— 只看总分容易漏掉"互相抵消"
    changed = [
        (r["item"]["q"], plain[i]["rank"], r["rank"])
        for i, r in enumerate(reranked)
        if plain[i]["rank"] != r["rank"]
    ]
    if changed:
        print("\n  名次有变化的题：")
        for q, before, after in changed:
            print(f"    {q[:28]:30s} {before or '未命中'} → {after or '未命中'}")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main()))