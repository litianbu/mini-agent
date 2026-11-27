# 第十二步：把向量存进 Milvus

S12-3。代码在 `app/rag/store.py` 和 `app/rag/index.py`。

## 要解决什么问题

向量算出来了，然后呢？可以放内存里，重启就没了；可以放 JSON 文件，
228 条还行，2 万条就要全量扫描一遍算余弦（每次查询几百毫秒起）。

向量库解决的是"在几十万条向量里，毫秒级找出最近的 10 条"。
我们用的是 Milvus —— 公司环境已经有服务，代码连过去就行。

## 核心概念

**库和表是两层，别混**。Milvus 的结构是：

```
服务器 ──┬── 库 database ──┬── 表 collection
        │                 └── …
        └── 库 database ─── …
```

建库是**顶层操作**，跟当前连哪个库无关；建表和增删查是**库内操作**，
跟着连接走。所以"我的表建到哪去了"这类问题，一定是连接里的库名不对。

**一张表就是一个知识库**，不用给每篇文档建表。行 = 片段，不是文件：
一篇 26 个片段的文档，在表里是 26 行。要加文档，把 md 丢进 `docs/`
再灌一次，不是建新表。

**幂等的实现是"先删后插"**。Milvus 的 `auto_id` 集合不能 upsert
（主键是库生成的，你不知道该覆盖哪一行）。所以按 `source` 删掉这篇的全部旧行，
再插新的。好处：重复跑不会产生重复数据；代价：删和插之间有一瞬间是空窗。

**写完立刻查不到，是正常的**。Milvus 是**最终一致**：insert 成功
不代表马上可见。实测灌完 228 条立刻 `count()` 只看到 212 条 ——
少的 16 条正是最后一篇。`flush()` 会把内存里的数据封成段，
封完立刻可查。所以流程是：写完 → flush → 再 count。

**软删除**。行有 `is_deleted` 字段，检索和计数都带
`filter="is_deleted == false"`。物理删除在向量库里代价高，
软删除还能留个记录。

## 代码地图

```
store.py
  get_client()            连库。库名来自配置，缺 URI/TOKEN 立刻报错
  ensure_collection()     不存在才建。返回"这次是否真的建了"
  build_schema(dim)       7 个字段：id / vector / source / heading /
                          content / chunk_index / is_deleted
  save_source()           先按 source 删旧行，再插新行 → 幂等
  search()                向量近邻，返回 list[Hit]
  flush() / count()       落盘 / 条数（都带软删除过滤）
  Hit                     一条结果的 dataclass

index.py（入口，不含新逻辑）
  --init      只建表
  --rebuild   全量重灌（逐篇覆盖）
  --file x.md 只灌一篇
  --count     多少条
  --search    纯向量检索
```

## 会踩的坑

**① `count(*)` 在 auto_id 集合上不能带 `id >= 0`**。主键是库生成的，
拿它当过滤条件会返回 0 —— 看起来像"数据没写进去"。

**② 距离度量在**建索引时**就固定了**。我们用 `COSINE` + `AUTOINDEX`。
建完再想换成 L2，只能重建集合。

**③ 环境变量会覆盖 `.env`**。pydantic-settings 的优先级是
"环境变量 > .env 文件"。好处是不改文件就能试另一个集合：

```bash
MILVUS_COLLECTION=miniagent_scratch uv run python -m app.rag.index --init
```

**④ 共享环境里只碰自己的名字**。我们约定 `<项目>_<用途>_<环境>`，
一台服务器上别人有 30 多个集合，撞名或误删都是事故。

## 验收

```bash
cd apps/backend

# 1. 建表（幂等，再跑一次只会说"已存在"）
uv run python -m app.rag.index --init

# 2. 空表
uv run python -m app.rag.index --count          # 0

# 3. 灌一篇，看每一步
uv run python -m app.rag.index --file s1-code-map.md

# 4. 全量灌（14 篇 228 条，约 6 秒）
uv run python -m app.rag.index --rebuild
```

关键几行：

```
    先删旧版    0 条        ← 第一次是 0，第二次跑就是 13
    再插新版    13 条
    flush       落盘完成    ← 不 flush 的话 count 会少最后一批
完成：1 篇 → 写入 13 片段
库里当前共有 13 条
```

**幂等验证**：连跑两次 `--file s1-code-map.md`，`--count` 必须还是 13。
变成 26 就说明"先删后插"没生效。

## 已知没做

- 没有物理删除。删文档后旧片段会留在表里（软删除只对付"用户删了某条"）。
  取舍是刻意的：宁可残留，也不要一次手滑清空 228 条。
- 没有做分区/多副本。语料小的时候没必要。

## 下一步

能存能查了，但"查得准不准"还没解决：向量近邻只判"像不像"，
不判"能不能回答"。下一步加精排（S12-4），并用 10 道题把它量出来。