"""BM25：按词匹配打分的检索。

为什么需要它（和向量检索的分工）：

    向量检索   "限流" 能搜到 "令牌桶"        —— 管**意思相近**
    BM25      "MAX_POOL" 必须字面出现        —— 管**精确词**

    两者是并排的两条路，不是替代关系。

为什么自己写而不是调库：
    这个算法的全部内容就是下面那一个公式。库会把它藏起来，
    自己写一遍，才知道 k1 / b 这两个数在调什么。
    代价是没有实现"分布式、增量更新"这些工程特性 —— 真正的
    大库（百万段）该换 Elasticsearch 或 Milvus 原生 BM25。

算法只有三步：
    切词  →  统计（每个词在几篇里出现、每篇多长）  →  打分排序
"""

from __future__ import annotations

import math
import re
from collections import Counter
from dataclasses import dataclass

# BM25 的两个经验参数（绝大多数场景用默认值，不用调）
K1 = 1.2  # 词频饱和速度：越大越"耐刷"，同一个词出现很多次才加分加到位
B = 0.75  # 长度归一化强度：1.0 = 完全按长度打折，0 = 完全不管长度

# 高频词过滤阈值：出现在超过 20% 文档里的词，一律不算分。
#
# 为什么必须有这一步（实测撞出来的）：
#   中文二元组会把问句切成 "有什 / 什么 / 么区 / 区别" 这类碎片，
#   它们几乎每篇文档里都有。不过滤的话，"MAX_POOL 和 top_k 有什么区别"
#   会因为"区别"这个词，把讲流式输出的段落排到第一 —— 真正的 max_pool
#   被淹没了。
#
# 为什么用比例阈值而不是维护一张停用词表：
#   停用词表要人肉维护、且和语料强相关；"占了多少篇文档"是数据自己说的。
#   20% 这个数是经验值：一个词如果五分之一的文档都有，它区分不出什么。
STOP_DF_RATIO = 0.2

# 语料太少时不启用比例规则。
#
# 为什么：3 段文档里 1 段含有某个词，占比就是 33% —— 按比例规则会被当成
# "太常见"过滤掉，而它其实只是语料太小。比例只有在样本够多时才有意义。
# 这个下限也让单元测试能用一个三五条的小语料测公式本身。
MIN_DOCS_FOR_DF_RULE = 20

# 疑问词碎片：问句里用来"问"的词，不是用来"找"的词。
#
# 为什么光靠比例阈值不够（实测数据）：
#   "什么" 出现在 39% 的段落 → 比例规则能挡掉
#   "怎么" 只出现在 11% 的段落 → 挡不掉，但它同样是噪声
#   原因很朴素："怎么/如何/多少"是提问方式，"限流/裁剪"才是检索内容。
#
# 这张表故意很小：只收"问法"，不收"内容词"。
# 像"区别"这种词看着像虚词，实际只出现在 3 段里（1%），是强信号，必须留着。
QUESTION_WORDS = frozenset(
    {"怎么", "么做", "如何", "多少", "什么", "为什", "是什", "有什",
     "哪个", "哪些", "是否", "为什", "怎样", "么样", "能不", "不能"}
)

# 中文按"连续汉字"成段，英文/数字按连续标识符成段。
# 注意 ASCII 里带上 _ . - —— 这样 MAX_POOL / search_docs / step-07.md 都是一整词，
# 否则会被切成 max、pool 两半，标识符就搜不到了。
_CJK = re.compile(r"[\u4e00-\u9fff]+")
_WORD = re.compile(r"[A-Za-z0-9_.\-]+")


def tokenize(text: str) -> list[str]:
    """把文本切成检索用的词。

    中文用**二元组（bigram）**，不加分词库：

        "上下文裁剪"  →  ["上下", "下文", "文裁", "裁剪"]

    为什么是二元组而不是 jieba：
      · 不加依赖，也不需要词典
      · "裁剪" 正好是一个二元组，所以"上下文裁剪"能被"裁剪"搜到
      · 缺点是单字查询搜不到（"桶"匹配不了"令牌桶"），这个项目里不常见

    英文/数字保持整词并转小写：MAX_POOL → max_pool，bge-m3 → bge-m3
    """
    tokens: list[str] = []

    for run in _CJK.findall(text):
        if len(run) == 1:
            tokens.append(run)
        else:
            tokens.extend(run[i : i + 2] for i in range(len(run) - 1))

    tokens.extend(w.lower() for w in _WORD.findall(text))
    return tokens


@dataclass
class BM25Index:
    """一份建好的索引。建完就不再变，查询只读。"""

    tf: list[Counter]  # 每篇的词频：tf[3]["裁剪"] = 这篇里"裁剪"出现几次
    df: Counter  # 每个词出现在**几篇**里（不是几次）
    lengths: list[int]  # 每篇的词数
    avgdl: float  # 平均词数，用来做长度归一化
    n: int  # 总篇数

    def idf(self, term: str) -> float:
        """词有多稀有。

        出现得越少，分越高：几乎每篇都有的词（"这个"）权重接近 0，
        只在两三篇里出现的词（"max_pool"）权重很高。

        +0.5 是平滑，避免 df=0 时除零，也让曲线更平滑。
        """
        df = self.df.get(term, 0)
        return math.log(1 + (self.n - df + 0.5) / (df + 0.5))

    def is_stopword(self, term: str) -> bool:
        """这个词不参与打分。

        三条规则，每条都是实测逼出来的：

          ① 单个汉字不成词
             中文二元组下，单字 token 只会在 "A 和 B" 这种被英文/数字
             隔开的地方冒出来（"MAX_POOL 和 top_k" → "和"）。
             实测它给了一个讲流式输出的段落 +2.48 分，纯噪声。

          ② 疑问词碎片
             见 QUESTION_WORDS。

          ③ 太常见（> STOP_DF_RATIO，且语料够多）
             见 STOP_DF_RATIO / MIN_DOCS_FOR_DF_RULE。
        """
        if len(term) == 1 and "\u4e00" <= term <= "\u9fff":
            return True
        if term in QUESTION_WORDS:
            return True
        if self.n < MIN_DOCS_FOR_DF_RULE:
            return False
        return self.df.get(term, 0) > self.n * STOP_DF_RATIO


def build(texts: list[str]) -> BM25Index:
    """给一批文本建索引。O(总词数)，249 段毫秒级。"""
    tf: list[Counter] = []
    df: Counter = Counter()
    lengths: list[int] = []

    for text in texts:
        tokens = tokenize(text)
        counts = Counter(tokens)
        tf.append(counts)
        lengths.append(len(tokens))
        df.update(counts.keys())  # 注意：update 的是"词的集合"，算的是篇数

    avgdl = sum(lengths) / len(lengths) if lengths else 0.0
    return BM25Index(tf=tf, df=df, lengths=lengths, avgdl=avgdl, n=len(texts))


def score(index: BM25Index, query: str, doc: int) -> float:
    """一篇文档对 query 的 BM25 分。

    公式（对 query 里的每个词累加）：

        IDF(t)  ×  tf × (k1 + 1)
                   ─────────────────────────────
                   tf + k1 × (1 - b + b × |D| / avgdl)

    分子分母里三个东西各管一件事：

      IDF   这个词有多稀有 —— "的"几乎不加分，"MAX_POOL"加很多
      饱和  出现 10 次不等于 10 倍分，超过 k1 后增长变慢
      归一  长文档天然更容易命中，按 |D|/avgdl 打折，b 控制打多重
    """
    if index.avgdl == 0:
        return 0.0

    counts = index.tf[doc]
    dl = index.lengths[doc]
    total = 0.0

    for term in set(tokenize(query)):  # 去重：同一个词在 query 里出现两次不重复加分
        if index.is_stopword(term):
            continue  # 高频虚词，见 STOP_DF_RATIO
        f = counts.get(term, 0)
        if f == 0:
            continue
        norm = 1 - B + B * dl / index.avgdl
        total += index.idf(term) * (f * (K1 + 1)) / (f + K1 * norm)

    return total


def search(index: BM25Index, query: str, *, k: int = 20) -> list[tuple[int, float]]:
    """返回前 k 篇的 (下标, 分数)，按分从高到低。

    只返回分数 > 0 的：一个词都没命中的文档不该占名次，
    否则 RRF 会给它一个"参与奖"名次，反而把真结果稀释了。
    """
    scored = [(i, score(index, query, i)) for i in range(index.n)]
    scored = [(i, s) for i, s in scored if s > 0]
    scored.sort(key=lambda pair: pair[1], reverse=True)
    return scored[:k]