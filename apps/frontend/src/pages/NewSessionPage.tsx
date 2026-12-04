/**
 * 聊天页面。两种进法用同一个组件：
 *   /              → 新会话（sessionId 为空，后端分配）
 *   /sessions/:id  → 打开历史会话（先读库，再接着聊）
 *
 * ── 这里踩过一个坑，值得记住 ──
 * 原来所有状态都在这一个组件里：先进 useSession() 拿数据，
 * 再把数据算成 initialBubbles 传给 useChatStream()。
 * 结果是"从历史会话进去偶尔是空白的"。
 *
 * 原因：useState(initialBubbles) 只在**第一次渲染**时看这个值。
 * 首次进入时请求还没回来，initialBubbles 是空数组；
 * 数据到了、组件重渲染，但 useState 的初始值早就用掉了，不会更新。
 * 之所以"偶尔"正常 —— React Query 有缓存，第二次进同一个会话时
 * 首次渲染就有数据了。
 *
 * 正确做法不是"用 useEffect 把新数据塞进 state"（那样要处理
 * 流式数据和历史数据的覆盖顺序），而是：**让这个组件晚点出生**。
 * 等数据到了再挂载它，初始值自然就是对的。下面的 key 干的就是这件事。
 */
import { useEffect, useLayoutEffect, useRef, useState } from "react";
import { useParams } from "react-router-dom";
import {
  Alert,
  Button,
  Flex,
  Input,
  Space,
  Spin,
  Tag,
  Timeline,
  Typography,
} from "antd";
import { Markdown } from "../components/Markdown";
import { cancelSession, useSession } from "../api/client";
import { useActiveSession } from "../context/activeSession";
import { useChatStream } from "../hooks/useChatStream";
import {
  collectCitations,
  groupBySource,
  parseCitations,
} from "../lib/citations";
import type { Bubble, StoredMessage, ToolStep } from "../types";

const STATUS_TAG = {
  idle: { color: "default", text: "空闲" },
  streaming: { color: "processing", text: "生成中…" },
  done: { color: "success", text: "完成" },
  error: { color: "error", text: "出错" },
} as const;

/** 收起状态下也要能看出结果，所以把状态压成几个字放在标题后面。 */
function toolSummary(tools: Bubble["tools"]): string {
  if (tools.some((t) => !t.done)) return "· 执行中…";
  const failed = tools.filter((t) => !t.ok).length;
  return failed === 0 ? "· 全部成功" : `· ${failed} 个失败`;
}

/** 库里的消息 → 界面气泡。纯函数，方便单独测。 */
export function toBubbles(messages: StoredMessage[] | undefined): Bubble[] {
  const bubbles: Bubble[] = [];

  // 工具结果先攒起来：它比"声明调用"的那条消息晚出现，
  // 要等后面遇到才能配进去。
  const results = new Map<string, { output: string; ok: boolean }>();
  for (const m of messages ?? []) {
    if (m.role === "tool" && m.tool_call_id) {
      results.set(m.tool_call_id, { output: m.content, ok: true });
    }
  }

  for (const m of messages ?? []) {
    if (m.role === "user") {
      bubbles.push({
        id: `db-${m.id}`,
        role: "user",
        text: m.content,
        reasoning: "",
        tools: [],
      });
      continue;
    }

    if (m.role !== "assistant") continue; // tool 那条已经并进去了

    // 把落库的 tool_calls 还原成界面上的工具步骤
    let tools: ToolStep[] = [];
    if (m.tool_calls) {
      try {
        const calls = JSON.parse(m.tool_calls) as Array<{
          id: string;
          function: { name: string; arguments: string };
        }>;
        tools = calls.map((c) => {
          const r = results.get(c.id);
          return {
            id: c.id,
            name: c.function.name,
            arguments: c.function.arguments,
            done: r !== undefined,
            ok: r?.ok ?? true,
            output: r?.output ?? "",
          };
        });
      } catch {
        // 坏数据不影响其它消息的显示
        tools = [];
      }
    }

    // 没正文也没工具调用的 assistant（比如纯声明后被中断），不占位
    if (!m.content && tools.length === 0) continue;

    const prev = bubbles[bubbles.length - 1];

    // 合并条件：上一条是助手气泡，且上一条是「只声明了工具、还没正文」。
    // 一轮工具调用在库里是两条 assistant 记录：
    //   第 1 条 content 为空（只有 tool_calls），第 2 条是最终回答。
    // 它们在界面上属于同一次回答，要并成一个气泡，否则会看到一大一小两个。
    if (
      prev &&
      prev.role === "assistant" &&
      prev.tools.length > 0 &&
      !prev.text &&
      tools.length === 0
    ) {
      prev.text = m.content;
      prev.reasoning = m.reasoning ?? prev.reasoning;
      continue;
    }

    bubbles.push({
      id: `db-${m.id}`,
      role: "assistant",
      text: m.content,
      reasoning: m.reasoning ?? "",
      tools,
    });
  }

  return bubbles;
}

/**
 * search_docs 的结果别整段贴原文。
 *
 * 那 300 字里大半是正文，用户真正想知道的是"查到了哪几段"。
 * 所以这里换一种画法：书名号样式的文件名 + 章节路径，
 * 原文仍然可以点开看（排查"检索到底返回了什么"时还要用）。
 *
 * 解析不出出处时（工具报错、或后端换了格式）退回原来的裸文本 ——
 * 宁可难看，也不能让内容凭空消失。
 */
function CiteHits({ output }: { output: string }) {
  const cites = parseCitations(output);

  if (cites.length === 0) {
    return (
      <Typography.Text className="msg-out">
        {output.slice(0, 300)}
        {output.length > 300 ? "…" : ""}
      </Typography.Text>
    );
  }

  return (
    <Flex vertical gap={4} className="msg-hits">
      {cites.map((c) => (
        <Flex key={`${c.source}-${c.heading}`} gap={6} align="baseline">
          <Tag className="msg-hit-tag">{c.source}</Tag>
          <span className="msg-hit-h">{c.heading}</span>
        </Flex>
      ))}
      <details className="msg-hit-raw">
        <summary>看原始输出</summary>
        <Typography.Text className="msg-out">
          {output.slice(0, 300)}
          {output.length > 300 ? "…" : ""}
        </Typography.Text>
      </details>
    </Flex>
  );
}

/** 一条消息。用户的和助手的长得不一样，这是"谁在说话"最直观的提示。 */
function Message({ bubble }: { bubble: Bubble }) {
  const isUser = bubble.role === "user";
  console.log("bubble", bubble.tools);
  // 这次回答引用了哪几篇笔记 —— 不展开工具卡片也要能看见。
  // 用户消息永远没有。
  const cites = isUser ? [] : collectCitations(bubble.tools);
  console.log("cites", cites);
  const groups = groupBySource(cites);
  console.log("groups", groups);
  // 助手这条还没吐任何东西时不要占位（刚发的请求还在等第一帧）
  const empty =
    !isUser && !bubble.text && !bubble.reasoning && bubble.tools.length === 0;
  if (empty) return null;

  return (
    <Flex
      vertical
      gap={8}
      align={isUser ? "flex-end" : "flex-start"}
      style={{ marginBottom: 20 }}
    >
      <div className={`msg ${isUser ? "msg-user" : "msg-bot"}`}>
        {/* 用户消息原样显示，保留换行 */}
        {isUser ? (
          <div className="msg-text">{bubble.text}</div>
        ) : (
          <>
            {bubble.reasoning && (
              <details className="msg-reasoning">
                <summary>思考过程</summary>
                <div>{bubble.reasoning}</div>
              </details>
            )}

            {bubble.tools.length > 0 && (
              // 用 <details> 而不是 antd Card：折叠/展开是浏览器原生行为，
              // 不需要 state，还自带无障碍支持（键盘能 Tab 到 summary）。
              // 默认收起 —— 工具输出往往很长，全展开会把回答挤到屏幕外。
              <details className="msg-tools">
                <summary>
                  工具调用 {bubble.tools.length} 个
                  <span className="msg-tools-state">
                    {toolSummary(bubble.tools)}
                  </span>
                </summary>

                <Timeline
                  className="msg-tools-body"
                  items={bubble.tools.map((t) => ({
                    color: t.done ? (t.ok ? "green" : "red") : "blue",
                    children: (
                      <Flex vertical gap={2}>
                        <Typography.Text code>{t.name}</Typography.Text>
                        <Typography.Text type="secondary" className="msg-arg">
                          {t.arguments}
                        </Typography.Text>
                        {t.done &&
                          (t.name === "search_docs" ? (
                            // 检索结果画出处，不贴原文
                            <CiteHits output={t.output} />
                          ) : (
                            <Typography.Text
                              className="msg-out"
                              style={{ color: t.ok ? undefined : "#ff7875" }}
                            >
                              {t.output.slice(0, 300)}
                              {t.output.length > 300 ? "…" : ""}
                            </Typography.Text>
                          ))}
                      </Flex>
                    ),
                  }))}
                />
              </details>
            )}

            {bubble.text && <Markdown>{bubble.text}</Markdown>}

            {/*
              回答的出处。
              为什么放在正文下面而不是塞进工具卡片：
              用户读到某句结论时想立刻知道"哪来的"，让他先展开工具卡片
              再翻一遍，等于没有出处。
              同一篇笔记的多段章节合并成一行，避免一次回答列十几行。
            */}
            {groups.length > 0 && (
              <div className="msg-cites">
                <span className="msg-cites-head">
                  参考来源 · {groups.length} 篇 / {cites.length} 段
                </span>
                {groups.map((g) => (
                  <div key={g.source} className="msg-cite">
                    <Tag className="msg-hit-tag">{g.source}</Tag>
                    <span className="msg-hit-h">{g.headings.join(" ｜ ")}</span>
                  </div>
                ))}
              </div>
            )}
          </>
        )}
      </div>
    </Flex>
  );
}

/**
 * 真正的聊天界面。
 *
 * 只在"该显示什么"已经确定之后才挂载 ——
 * 历史会话要等数据回来，新会话立刻就能挂载（初始气泡为空）。
 */
function ChatView({
  initialBubbles,
  sessionId,
  title,
  remoteStatus,
}: {
  initialBubbles: Bubble[];
  sessionId?: number;
  title?: string;
  /** 服务端记录的生成状态。只有"别的标签页/后台还在生成"时才有意义。 */
  remoteStatus?: string;
}) {
  const [input, setInput] = useState("");
  const bottom = useRef<HTMLDivElement>(null);
  const chat = useChatStream(initialBubbles, sessionId);

  // 告诉侧栏"我现在显示的是几号会话"，它据此高亮。
  //
  // 用 useLayoutEffect 而不是 useEffect：这个值要在浏览器绘制之前写好，
  // 否则会有一帧的高亮错位（侧栏先按旧路径画一次，再跳到新值）。
  const { setActiveSessionId } = useActiveSession();
  const shownId = sessionId ?? chat.sessionId ?? null;
  useLayoutEffect(() => {
    setActiveSessionId(shownId);
  }, [shownId, setActiveSessionId]);

  // 新会话第一次发消息后，后端会分配 id。
  // 把它写进地址栏 —— 这样刷新还能回到这段对话。
  //
  // 为什么用 history.replaceState 而不是 react-router 的 navigate：
  //   navigate 会让路由真正切换，而 "/" 和 "/sessions/:id" 是两个路由，
  //   组件会被卸载重挂 → 正在进行的流断了，已经收到的文字也丢了。
  //   replaceState 只改地址栏，不通知路由，组件不受影响。
  useEffect(() => {
    if (sessionId == null && chat.sessionId != null) {
      window.history.replaceState(null, "", `/sessions/${chat.sessionId}`);
    }
  }, [chat.sessionId, sessionId]);

  // 新内容出现时自动滚到底部，否则流式输出时用户得手动拖
  useEffect(() => {
    bottom.current?.scrollIntoView({ block: "end", behavior: "smooth" });
  }, [chat.bubbles]);

  // 停止 = 让后端真的停 + 断开本地连接。
  //
  // 两件事都要做，缺一不可：
  //   只断连接  → 后端还在跑，还在烧 token（B-1 之后的真实行为）
  //   只发取消  → 本地这条流还挂着，界面还在等新内容
  const handleStop = () => {
    const sid = sessionId ?? chat.sessionId;
    if (sid != null) void cancelSession(sid);
    chat.stop();
  };

  const submit = () => {
    chat.send(input);
    setInput("");
  };

  return (
    <Flex vertical style={{ height: "100%", width: "100%" }}>
      {/* 顶栏 */}
      <Flex align="center" gap={12} className="chat-head">
        <Typography.Title level={5} style={{ margin: 0 }} ellipsis>
          {title || "新会话"}
        </Typography.Title>
        <Tag>{chat.model}</Tag>
        <Tag
          color={STATUS_TAG[chat.status].color}
          style={{ marginInlineStart: "auto" }}
        >
          {STATUS_TAG[chat.status].text}
        </Tag>
      </Flex>

      {/* 消息区：自己滚动 */}
      <div className="chat-scroll">
        <div className="chat-body">
          {chat.bubbles.map((b) => (
            <Message key={b.id} bubble={b} />
          ))}

          {chat.bubbles.length === 0 && (
            <Typography.Text type="secondary">
              在下面问一句试试 —— 它可以用工具读文件、跑命令。
            </Typography.Text>
          )}

          {/* 后台还在生成：告诉用户"等一会儿就有"，别以为答案丢了。
              这正是"切走再切回来"最容易误解的地方 —— 库里还没有回答，
              但回答确实在生成。 */}
          {remoteStatus === "generating" && !chat.busy && (
            <Alert
              type="info"
              showIcon
              message="这个回答还在后台生成…"
              description="生成完会自动出现，不用刷新页面。"
              style={{ marginTop: 8 }}
            />
          )}

          {chat.error && (
            <Alert
              type="error"
              showIcon
              message={chat.error}
              style={{ marginTop: 8 }}
            />
          )}

          {chat.meta && (
            <Typography.Text type="secondary" className="chat-meta">
              {chat.meta}
            </Typography.Text>
          )}

          <div ref={bottom} />
        </div>
      </div>

      {/* 输入区 */}
      <div className="chat-input">
        <div className="chat-body">
          <Space.Compact style={{ width: "100%", alignItems: "flex-end" }}>
            <Input.TextArea
              value={input}
              onChange={(e) => setInput(e.target.value)}
              onKeyDown={(e) => {
                if (e.key === "Enter" && !e.shiftKey) {
                  e.preventDefault();
                  submit();
                }
              }}
              placeholder="问点什么…（Enter 发送，Shift+Enter 换行）"
              autoSize={{ minRows: 2, maxRows: 6 }}
              disabled={chat.busy}
            />
            <Button
              type="primary"
              onClick={submit}
              disabled={chat.busy || !input.trim()}
            >
              发送
            </Button>
            <Button danger onClick={handleStop} disabled={!chat.busy}>
              停止
            </Button>
          </Space.Compact>
        </div>
      </div>
    </Flex>
  );
}

export default function NewSessionPage() {
  // 路由是 /sessions/:id 时 id 有值，/ 时为空
  const { id } = useParams();
  const sessionId = id ? Number(id) : undefined;

  const { data: detail, isLoading, error } = useSession(sessionId);

  // 生成结束时换一个 ChatView 实例。
  //
  // 为什么要"换实例"而不是"更新 props"：ChatView 的消息在 useChatStream
  // 里是 useState 初始化的（只在挂载时读一次）。数据重新拉回来之后，
  // props 变了但 state 不会跟着变 —— 界面上还是"只有提问"。
  // 换 key 是最省事、也最不容易出错的办法：新实例拿到的 initialBubbles
  // 就是最新的。
  //
  // 只在 generating → 其它 的那一刻换。平时不换，
  // 否则每次轮询都会重挂载，滚动位置和正在进行的流都会被打断。
  const [version, setVersion] = useState(0);
  const prevStatus = useRef<string | undefined>(undefined);
  useEffect(() => {
    // 只在"正常生成完"时换实例。
    // 被停止（interrupted）时不换 —— 换了会按库里的内容重画，
    // 而库里没有半截回答，用户刚看到的文字会突然消失。
    if (prevStatus.current === "generating" && detail?.status === "idle") {
      setVersion((v) => v + 1);
    }
    prevStatus.current = detail?.status;
  }, [detail?.status]);

  // 历史会话：数据没到之前先别挂载聊天组件（原因见文件顶部那段）
  if (sessionId !== undefined && isLoading) {
    return (
      <Flex align="center" justify="center" style={{ height: "100%" }}>
        <Spin tip="正在读取会话…">
          <div style={{ width: 120, height: 40 }} />
        </Spin>
      </Flex>
    );
  }

  if (sessionId !== undefined && error) {
    return (
      <Flex
        align="center"
        justify="center"
        style={{ height: "100%", padding: 24 }}
      >
        <Alert
          type="error"
          showIcon
          message="这个会话读不出来"
          description={`${String(error)}。可能是已被删除。`}
        />
      </Flex>
    );
  }

  // key 是关键：换了会话（或从"新会话"第一次拿到 id）就换一个实例，
  // 让 useChatStream 的初始值重新生效。
  return (
    <ChatView
      key={`${sessionId ?? "new"}:${version}`}
      initialBubbles={toBubbles(detail?.messages)}
      sessionId={sessionId}
      title={detail?.title}
      remoteStatus={detail?.status}
    />
  );
}
