# 总体规划

> 这份文档回答三个问题：**做什么、用什么做、按什么顺序做。**
> 后面每一步的笔记（`step-0X.md`）都是它的展开。

## 一、目标与非目标

**目标**

1. 从零手写一个能读写文件、执行命令的编码 agent，每一行都能讲清楚为什么。
2. 代码量控制在"能一口气读完"的范围内：每步新增 ≤ 250 行。
3. 每一层都可以替换：换模型、换 UI、换存储，不用重写其他部分。
4. 不用 API key 也能跑通全链路（内置假模型），开发和演示不花钱。

**非目标**（明确不做，避免范围膨胀）

- 不追求生产级性能、多租户、权限体系。
- 不引入 agent 框架（LangChain / LlamaIndex）——它们会把你要看的机制遮住。
- 不做权限审批 UI（先留 TODO，等核心跑通再说）。

## 二、技术栈

| 层 | 选型 | 为什么是它 | 考虑过的替代 |
|---|---|---|---|
| 后端语言 | **Python 3.11+** | 服务端主流；AI 生态就在这门语言里 | Node/TS 也能写，但没必要用一个语言包办两端 |
| Web 框架 | **FastAPI** | 类型即文档，`/docs` 自动生成；天生支持流式响应 | Flask（异步流要自己搭）、Django（对本项目太重） |
| ASGI 服务器 | **uvicorn** | FastAPI 的官方搭配，自带热重载 | hypercorn |
| HTTP 客户端 | **httpx** | 同时支持 sync/async，支持流式读取 | requests（不支持 async 和流式） |
| 配置 | **pydantic-settings** | 环境变量 + `.env` 一处收口，还能做类型校验 | 手写 `os.getenv`（会散落各处） |
| 依赖管理 | **uv** | 装得快；`uv.lock` 保证可复现 | pip + requirements.txt、poetry |
| 前端 | **React 19 + TypeScript** | 生态最大；类型系统能把契约错误挡在编译期 | Vue（也完全够用）、原生 JS（契约靠人脑记） |
| UI 组件库 | **Ant Design 6** | 后台界面开箱即用，中文语境最贴；暗色主题一行配置就能开 | 手写 CSS（本项目先写过一版，能用但费时间）、Tailwind（还要自己搭组件）、MUI（Material 风格） |
| 前端路由 | **React Router 7** | 事实标准；布局路由让侧边栏只渲染一次 | TanStack Router（类型更强，但更重） |
| 数据请求 | **TanStack Query 5** | 缓存、去重、失效、加载态开箱即用；S5 的会话列表正好用它 | SWR（更轻但生态小）、RTK Query（要引入 Redux） |
| 数据库 | **SQLAlchemy 2.0 + Alembic**（S5） | 主流、类型友好、换数据库只改 URL | 裸驱动手写 SQL（易出事故）、Django ORM（非 Django 项目） |
| 构建工具 | **Vite** | 启动毫秒级，热更新顺手 | Next.js（本项目不需要 SSR 和路由） |
| 包管理 | **pnpm workspace** | 单仓多包；快、省磁盘 | npm / yarn |
| 传输协议 | **SSE**（`text/event-stream`） | 单向、纯 HTTP、无需额外协议，正好匹配"边说边发" | WebSocket（双向能力用不上，还多一套握手/心跳） |
| 数据格式 | **JSON 事件** | 人能读、浏览器能直接解析、日志能直接 grep | 二进制/压缩协议（过早优化） |

**一个刻意的取舍：** 前端用 TS，后端用 Python，跨语言的代价是契约要手动同步
（`events.py` ↔ `types.ts`）。这是真实项目里的常态，也是本项目的教学点之一 ——
我们会用"契约先行 + 类型检查"来控住它。

## 三、仓库结构

```
mini-agent/
├── apps/
│   ├── backend/                  Python · FastAPI · uv
│   │   └── mini_agent/
│   │       ├── main.py           应用入口：组装路由 + 托管前端产物
│   │       ├── cli.py            终端入口（同一份事件流，换个出口）
│   │       ├── core/             基础设施：config / database
│   │       ├── agent/            ★ 核心，与 HTTP/DB 无关
│   │       │   ├── events.py     事件契约（5 种事件 + to_sse）
│   │       │   ├── delta.py      模型增量的形状
│   │       │   ├── loop.py       心脏：Delta → 事件
│   │       │   └── llm/          client（发请求）/ sse（分帧）/ mock（假模型）
│   │       ├── api/              HTTP 层
│   │       │   ├── deps.py       依赖注入（S5 加 get_db）
│   │       │   └── routes/       chat / health
│   │       ├── schemas/          请求响应模型（与 events 分开）
│   │       ├── models/           表定义（Base / ChatSession / Message）
│   │       └── services/         ⏳ S5：业务编排
│   └── frontend/                 React · TypeScript · Vite
│       └── src/
│           ├── main.tsx          挂载：Router + QueryClient + antd ConfigProvider
│           ├── App.tsx           路由表
│           ├── layouts/          外壳（侧栏只渲染一次）
│           ├── pages/            页面
│           ├── hooks/            useChatStream（流式状态机）
│           ├── api/              index（SSE 解析）+ client（React Query hooks）
│           └── types.ts          手抄后端的契约
├── docs/                         规划 + 每一步的笔记
├── package.json                  根脚本
├── pnpm-workspace.yaml
└── README.md
```

`apps/` 下两个目录平级，互不 import，**只通过 HTTP 上的 JSON 说话**。

### 为什么后端要这么多层

一句话概括每层的"不知道"：

| 层 | 知道什么 | **不知道**什么 |
|---|---|---|
| `api/` | HTTP、请求体、连接断开 | 模型怎么调用 |
| `agent/` | 事件、循环、工具 | HTTP、数据库、前端 |
| `llm/` | 请求格式、SSE 分帧 | 谁在调用它 |
| `models/` | 表结构 | 怎么连库、业务规则 |
| `services/` | 业务流程（先存再调） | 具体怎么存、怎么发 |

**"不知道什么"比"知道什么"更能说明一个模块的边界。**
分层不是为了好看，是为了改一处时不牵动别处。

## 三点五、数据库（连接层已接通）

MySQL 9.7.2 · utf8mb4 · 库名 `mini_agent`

### 目录怎么分的

```
mini_agent/
├── models/
│   └── __init__.py    ← 表长什么样（Base / ChatSession / Message）
└── core/
    ├── config.py      ← 配置（含数据库地址、端口、库名）
    └── database.py    ← 怎么连上（engine / SessionLocal / get_db / 建表）
```

**为什么叫 `models` 不叫 `db`**：
`db` 太笼统 —— 看名字不知道里面是表结构还是连接代码。
`models` 是这个概念的标准叫法（Django、Rails、FastAPI 教程都这么叫），
看到目录名就知道"表定义在这里"。连接代码属于基础设施，归 `core/`。

想加表 → 改 `models/__init__.py`
想改连接池 → 改 `core/database.py`
想知道密码从哪来 → 改 `core/config.py`（密码本身在 `.env`）

### 配置全部收口在 config.py

```python
db_driver: str = "mysql+aiomysql"   # 公共配置，写在源码里
db_host: str   = "127.0.0.1"
db_port: int   = 3306
db_user: str   = "root"
db_name: str   = "mini_agent"
db_password: str = ""               # ← 只在 .env 里出现，源码永远是空
```

所以 `.env` 里只有一行 `DB_PASSWORD=...`。
**公共的进 config.py，机密的进 .env** —— 这条线划清楚，
就不会有人把密码写进源码，也不会有人为了改个端口去翻文档。

要接别的库，只改 `db_driver`：
`mysql+aiomysql` / `postgresql+asyncpg` / `sqlite+aiosqlite`

### 两条命令

```bash
cd apps/backend && uv run python -m mini_agent.core.database   # 建表
curl localhost:8787/api/health                                 # 看 db 字段
```

### 关键设计决定

| 决定 | 为什么 |
|---|---|
| **异步驱动** `aiomysql` | 后端整个是 async；同步驱动会阻塞事件循环，流式接口最受伤 |
| **一个 engine**，不是每请求一个 | engine 内部有连接池，反复新建等于反复握手，几十个请求就打满连接数 |
| **`pool_pre_ping=True`** | MySQL 会悄悄断开闲置连接（wait_timeout），不 ping 首次查询就报 `server has gone away` |
| **`expire_on_commit=False`** | 默认值会在 commit 后让属性失效，async 里触发 `MissingGreenlet` |
| **`longtext` 而非 `text`** | MySQL 的 TEXT 上限 64KB，长回答会爆 |
| **表类叫 `ChatSession`** | SQLAlchemy 已有 `Session`（连接会话）。两个"会话"撞名最坑人 |
| **密码 `quote_plus` 转义** | 密码里有 `@ / #` 会直接把 URL 拆坏 |
| **没配密码就 `disabled`** | 和 MOCK 同一思路：默认能跑，想要完整能力再配 |

### ⚠️ 两件待办

1. **别长期用 `root`**。建个专用账号只给 `mini_agent` 库权限：
   ```sql
   CREATE USER 'mini_agent'@'localhost' IDENTIFIED BY '...';
   GRANT ALL PRIVILEGES ON mini_agent.* TO 'mini_agent'@'localhost';
   ```
2. **改表结构时 `create_all` 不管用**。它只建缺失的表，不会给已存在的表加列。
   第一次要改列时，就该让 alembic 接手。

## 四、唯一的耦合点：事件契约

后端 `apps/backend/mini_agent/events.py` 定义 5 种事件，
前端 `apps/frontend/src/types.ts` 是它的手写镜像：

| 事件 | 时机 | 前端表现 |
|---|---|---|
| `start` | 流开始 | 显示模型名 / MOCK 标识 |
| `reasoning` | 模型思考中 | 灰色小字 |
| `text` | 正文增量 | 追加到正文 |
| `done` | 正常结束 | 显示耗时、字数 |
| `error` | 出错 | 红色提示 |

**规则：契约只增不改。** 加功能 = 加一种事件，而不是改已有字段。
这样前端可以渐进增强，老代码不会突然坏掉。

## 五、路线图

| 步骤 | 主题 | 你会学到 | 预计 | 状态 |
|---|---|---|---|---|
| S1 | 流式输出 | `stream: true`、SSE 分帧、增量渲染 | 半天 | ✅ |
| S2 | 前后端分离 | 分层、契约、代理、Monorepo | 半天 | ✅ |
| S3 | 工具循环 | `tool_calls` 累积、`tool_call_id` 配对、循环刹车 | 半天 | ✅ 完成 |
| S4 | 工具集扩充 | edit 精确替换、grep 内容搜索、路径越界防护 | 1 天 | ✅ 完成 |
| S5 | 会话持久化 | 存进 MySQL、恢复会话、会话列表 | 半天 | ✅ 完成 |
| S6 | 上下文管理 | 裁剪 vs 摘要、token 估算 | 半天 | ✅ 完成（L0 主动跳过） |
| S7 | HTTP 加固 | 超时、限流、错误码、取消传播 | 半天 | ✅ 完成 |
| S8 | 界面打磨 | 工具调用可视化、Markdown 渲染、出处展示 | 1 天 | 🟡 进行中（S8-1 出处展示 ✅） |
| S9 | 子 agent + 多模型 | 任务委派、模型路由 | 1 天 | 待做 |
| S10 | MCP | stdio 协议、外部工具接入 | 1 天 | ✅ 完成（S10-4 跳过） |
| S11 | 评测集 | 10 个固定用例、回归验证 | 半天 | 🟡 部分（RAG 检索 10 题已做） |
| S12 | RAG | 切分、向量化、Milvus、召回 + 精排、接进 agent | 1 天 | ✅ 完成（S12-1～5） |
| S13 | query 改写 | 多查询并行召回、只补位不抢位 | 半天 | 🟡 已实现，默认关（实测无收益，见 step-16） |
| S13-2 | 关键词检索 | BM25、中文切词、补位合并 | 半天 | 🟡 已实现，默认关（见 step-17） |
| S14 | 生成解耦 | 发布/订阅、状态机、显式取消 | 半天 | ✅ 完成（见 step-18） |

合计 7 天左右（按每天投入 2–3 小时算，实际会更快 —— 越往后越顺手）。

**S1 和 S2 是地基**：没有流式，agent 的工具调用过程会像卡死；
没有分层和契约，后面每加一个功能都要改动所有文件。

## 六、开发约定

1. **契约先行。** 先想清楚"前端需要什么事件"，再写实现。改契约要同时改两侧。
2. **每步可运行。** 任何一步结束时，`pnpm dev:backend` + `pnpm dev:frontend` 必须是通的。
3. **一步一个概念。** 不在一格里同时塞流式 + 工具 + 存储。
4. **注释写"为什么"，不写"是什么"。** `i += 1  # 加一` 是噪音；
   "这里必须 flush，否则代理会攒一批再发" 才是信息。
5. **默认能离线跑。** 没有 API key 自动进 MOCK 模式，整条管道照常工作。
6. **命名：** Python 用 `snake_case`，TS 用 `camelCase`，
   但**跨网络的 JSON 字段以服务端为准**（所以是 `finish_reason`，不是 `finishReason`）。
7. **每步结束由你验收。** 我改完 → 你亲自跑一遍 → 确认没问题再进入下一步。

## 七、怎么读这些文档

按顺序读，`step-0X.md` 与路线图的步骤号一一对应。
每份 step 文档结构固定：

```
要解决什么问题 → 核心概念 → 代码地图 → 会踩的坑 → 验收方法 → 下一步
```

遇到看不懂的，先看那份文档的"核心概念"，再回头看代码 —— 顺序反了会很痛苦。

## 八、现在在哪

**S1～S7、S10、S12 全部已完成**（RAG 这条线：切分 → 向量化 → 落库 → 检索 → 接进 agent）。
S8 进行中（S8-1 出处展示已完成，工具调用可视化此前已有）。S9（子 agent）、S11（评测集扩容）待做。
S13-1（query 改写）已实现但**默认关闭** —— 实测在这套语料上没有可测收益，
原因和数字见 [step-16](step-16.md)。下一步优先级最高的是**清语料**，不是加功能。

- 前端 <http://localhost:5180>
- 后端 <http://127.0.0.1:8787>，API 文档在 `/docs`
- 数据库 `mini_agent`（建表：`uv run python -m app.core.database`）
- **8 个工具**：`glob` / `grep` / `read_file` / `edit` / `write_file` / `bash`
  / `search_docs`（查笔记）
  + `mcp__weather__get_weather`（来自 MCP）

### 一步步做了什么

| 步骤 | 文档 | 核心 |
|---|---|---|
| S1 | [step-01](step-01.md) | SSE 分帧、增量渲染 |
| S2 | [step-02](step-02.md) | 分层、事件契约、Monorepo |
| S3 | [step-03](step-03.md) | `tool_calls` 累积、`tool_call_id` 配对、循环刹车 |
| S4 | [step-04](step-04.md) | `edit` 精确替换、`grep`、路径越界防护 |
| S5 | [step-05](step-05.md) | 消息落库、会话恢复、工具调用回放 |
| S6-1 | [step-06](step-06.md) | token 用量可见 |
| S6-2 | [step-07](step-07.md) | 上下文裁剪（L1 滑动窗口） |
| S7 | [step-08](step-08.md) | 限流、超时、取消传播 |
| S10 | [step-09](step-09.md) | MCP 接入外部工具 |
| S12-1 | [step-10](step-10.md) | 语义边界切分、代码块保护、重叠 |
| S12-2 | [step-11](step-11.md) | 向量化：分批、幂等重试、维度校验 |
| S12-3 | [step-12](step-12.md) | Milvus：库表两层、先删后插、flush 才可见 |
| S12-4 | [step-13](step-13.md) | 召回 + rerank、失败降级、10 题评测 |
| S12-5 | [step-14](step-14.md) | search_docs 工具、描述即路由、输出限长 |
| S8-1 | [step-15](step-15.md) | 出处展示：可追溯、解析约定格式、解析不出退回原文 |
| S13-1 | [step-16](step-16.md) | query 改写：并行召回、RRF、只补位不抢位（默认关） |
| S13-2 | [step-17](step-17.md) | BM25：中文切词、补全单字、补位合并（默认关） |
| S14 | [step-18](step-18.md) | 生成与请求解耦：订阅补发、三态状态机、显式取消 |

### 实测数据（决定后续阈值的依据）

| 项目 | token |
|---|---|
| 系统提示词（2100 字） | ≈ 1200 |
| 一次普通问答 | ≈ 1400 入 / 75 出 |
| 一次带工具调用的提问（2 轮） | ≈ 3100 入 / 272 出 |
| 中文换算 | 1 token ≈ 1.73 汉字 |

### 主动跳过的部分

这些不是忘了，是**权衡后不做**。记下来，免得以后以为是漏的。

**L0 工具输出治理（S6 的第二半）**

- 现状：`shell.py` 只留前 4000 字符，末尾的报错被切掉
  （报错通常在最后，是最该看的地方）
- 想做的：头尾切割（前 1000 + 后 3000）、超大输出落盘返回路径
- 为什么跳过：学习项目，优先级是理解原理而非完备性
- 已知后果：超大工具输出可能被整轮裁掉，表现为偶发"打转 8 轮、0 字输出"

**S10-4 MCP 生命周期**

- 现状：懒启动、无重连、超时写死 20 秒
- 想做的：启动预热、崩溃重连、超时配置
- 为什么跳过：生产环境才有意义

### 遗留的小问题（已知，未处理）

| 问题 | 表现 | 修法 |
|---|---|---|
| 切换会话会中止当前回答 | 半截内容不入库，切回来以为回答消失了 | 保存半截 + 标记，或切换前弹确认框 |
| 限流是进程内状态 | `--workers 4` 时每个 worker 各记一份 | 换 Redis（`SET NX EX`） |
| httpx 每次新建 client | 失去连接复用 | 改成全局 client |
| `CORS` 允许所有来源 | 生产环境不安全 | 收窄 origins |

### 一个值得记住的教训

15 个测试全绿之后做了**变异测试**（故意把配对逻辑删掉，看会不会红），
结果新加的用例照样绿 —— 因为那组数据里"声明"很小，
跟着结果一起装进来了，边界根本没机会落在两者之间，纯属运气。

真正危险的是"声明巨大、结果极小"（`write_file` 的 arguments 里是
一整个文件）。补上这个用例，再注入同样的 bug，才抓到。

**测试绿 ≠ 测试有用。要故意改坏实现，看它守不守得住。**

这个项目后面每一步都做了变异测试，包括：
- S7：删掉总时长超时 → 测试**挂死 25 秒**（不是断言失败，是永不返回）
- S7：退回轮询 → 静默场景超时失败
- S10：不路由 MCP → 3 条失败
