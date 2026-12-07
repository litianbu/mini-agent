# mini-agent

一个**从零手写**的迷你编码 agent。没有 LangChain、没有 SDK，
每一行代码都能讲清楚为什么这么写。

目标不是"造一个好用的产品"，而是**让你彻底看懂 agent 是怎么工作的** ——
然后你就能用任何语言、任何框架重写它。

> **先读 [docs/00-plan.md](docs/00-plan.md)** —— 那里讲清楚了技术栈怎么选、
> 总共要走到哪、每一步产出什么。下面只是摘要。

## 现在到哪了

| 步骤 | 内容 | 笔记 | 状态 |
|---|---|---|---|
| S1 | 流式输出：字一个个蹦出来 | [step-01](docs/step-01.md) | ✅ |
| S2 | 前后端分离：分层、契约、代理 | [step-02](docs/step-02.md) | ✅ |
| S3 | 工具循环：让模型能读文件、跑命令 | [step-03](docs/step-03.md) | ✅ |
| S4 | grep 和 edit：按内容搜、精确改 | [step-04](docs/step-04.md) | ✅ |
| S5 | 会话持久化：存库、历史列表、续聊 | [step-05](docs/step-05.md) | ✅ |
| S6 | token 用量可见 + 上下文裁剪 | [step-06](docs/step-06.md) · [step-07](docs/step-07.md) | ✅ |
| S7 | HTTP 加固：限流、超时、取消传播 | [step-08](docs/step-08.md) | ✅ |
| S8-1 | 界面打磨：把出处显示出来 | [step-15](docs/step-15.md) | ✅ |
| S9 | 子 agent + 多模型路由 | — | 待做 |
| S10 | MCP：接入外部工具 | [step-09](docs/step-09.md) | ✅ |
| S11 | 评测集 | [scripts/eval_rag.py](apps/backend/scripts/eval_rag.py) | 🟡 部分（检索 10 题） |
| S12 | RAG：切分、向量化、Milvus、召回 + 精排、接进 agent | [step-10](docs/step-10.md) ～ [step-14](docs/step-14.md) | ✅ |
| S13 | query 改写 / BM25 关键词检索 | [step-16](docs/step-16.md) · [step-17](docs/step-17.md) | 🟡 已实现，默认关 |
| S14 | 生成与请求解耦：切走、切回、停止 | [step-18](docs/step-18.md) | ✅ |

每一份 step 文档都按「要解决什么 → 核心概念 → 代码地图 → 会踩的坑 →
验收方法 → 下一步」写，**看完就跑一遍**。

## 它现在能做什么

- **流式回答**：字一个个出来，工具调用过程也看得见
- **用工具**：读文件、写文件、精确编辑、按内容搜、跑命令
- **会话**：历史列表、续聊、切走再切回来答案不丢、能真的停止
- **知识库**：`docs/` 灌进 Milvus，回答里带出处（可点回原文）
- **MCP**：接外部工具进程（stdio 协议）
- **限流**：一个会话同时只跑一条生成；跨会话互不影响

## 结构

```
mini-agent/
├── apps/
│   ├── backend/   Python 3.12 · FastAPI · httpx · SQLAlchemy · Milvus
│   │   ├── app/agent/       agent 循环、工具、MCP
│   │   ├── app/api/         HTTP 层（路由、SSE、流式桥）
│   │   ├── app/services/    会话、后台生成
│   │   ├── app/rag/         切分、向量化、检索、BM25
│   │   └── tests/           258 条测试（大部分不需要真实接口）
│   └── frontend/  React 19 · TypeScript · Vite · antd · React Query
├── docs/          每一步的笔记（也会被灌进知识库）
└── scripts/       guard.sh（仓库自检）、eval_rag.py（评测）
```

两个应用平级，谁都不 import 谁，只靠一份**事件契约**耦合
（`apps/backend/app/agent/events.py` ↔ `apps/frontend/src/types.ts`）。

## 快速开始

```bash
# 依赖
pnpm install                          # 前端
(cd apps/backend && uv sync)          # 后端（uv: brew install uv）

# 配置（不填 key 也能跑，会走本地假模型）
cp .env.example .env
```

**数据库是可选的**：不填 `DB_PASSWORD` 就关闭持久化，agent 照常跑，
只是会话不会保存。要用就把密码填上，然后建表：

```bash
cd apps/backend && uv run python -m app.core.database
```

> 建表只会**创建缺失的表**，不会给已有表加列。
> 拉下新版本的代码后如果报 `Unknown column`，需要手动 `ALTER TABLE` ——
> 具体语句写在对应的 step 文档里。

**知识库也是可选的**：不灌库 agent 照样能聊，只是没有 `search_docs` 工具。

```bash
cd apps/backend && uv run python -m app.rag.index --rebuild
```

开发：

```bash
pnpm dev:backend                     # 后端 → http://127.0.0.1:8787（带热重载）
pnpm dev:frontend                    # 前端 → http://localhost:5180
```

打开 <http://localhost:5180>，输入一句话 —— 不用等整段生成完，
文字会一个个蹦出来。

不想开浏览器？命令行也行：

```bash
pnpm cli "用一句话介绍你自己"
```

## 常用命令

| 命令 | 作用 |
|---|---|
| `pnpm dev:backend` / `pnpm dev:frontend` | 起后端 / 前端 |
| `pnpm test` | 跑全部测试（前端 vitest + 后端 pytest） |
| `pnpm typecheck` | 前端类型检查 |
| `pnpm build` | 构建前端；之后 `pnpm dev:backend` 一个进程就能跑全站 |
| `pnpm cli "..."` | 命令行里跑一次对话 |
| `./scripts/guard.sh --check` | 仓库自检（文档链接、命名、结构） |
| `cd apps/backend && uv run python scripts/eval_rag.py` | 检索评测（10 题） |
| `cd apps/backend && uv run python -m app.rag.index --ask "…"` | 直接问知识库（不走模型） |

后端 API 文档在 <http://127.0.0.1:8787/docs>（FastAPI 自动生成）。

## 设计上几个刻意的决定

- **错误也是事件**，不是异常。流一旦开始，HTTP 状态码就没法改了，
  唯一的通知渠道是流本身。
- **契约先行**。`events.py` 在写实现之前就定好了，
  所以加功能是"加一个事件类型"，不是"重构"。
- **"看"和"算"要分开**。断开连接只表示"先不看"，不代表"不要了"；
  想真的停，要用显式接口。理由见 [step-18](docs/step-18.md)。
- **自带假模型**。没有 API key 也能把整条管道跑通 ——
  前端开发、演示、测试都不用花钱。
- **两套传输，一个核心**。HTTP 和 CLI 用的是同一个 `chat()` 生成器。
- **注释写"为什么"，不写"是什么"**。这是这个项目的教学载体。

## 环境要求

- Node ≥ 20 + pnpm
- Python ≥ 3.12 + [uv](https://docs.astral.sh/uv/)
- 可选：MySQL 8（会话持久化）、Milvus（知识库检索）
- 想接真模型：`.env` 里填 `DEEPSEEK_API_KEY`（默认 `deepseek-flash`，
  也支持任何 OpenAI 兼容接口）
