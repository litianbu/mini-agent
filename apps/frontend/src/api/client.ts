/**
 * React Query 的全局配置 + 所有"普通请求"的 hook。
 *
 * ── 为什么流式那段不放在这里 ──
 * React Query 擅长的是「请求 → 缓存 → 失效 → 重取」这一套。
 * 但聊天是**一次请求、持续推送、逐字出现**：
 *   · 没有"缓存"的概念（每次对话都是新的）
 *   · 没有"重取"的意义（重发一遍就是另一段对话）
 *   · 数据是无限追加的，不是一次到位的快照
 * 所以流式留在 useChatStream 里手写，这里只管能缓存的接口。
 *
 * 反过来，S5 的「会话列表 / 会话详情」就非常适合 React Query ——
 * 那时这里的代码会真正派上用场。
 */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { errorMessage } from "./errors";
import type { SessionDetail, SessionSummary } from "../types";

export interface Health {
  ok: boolean;
  version: string;
  mock: boolean;
  model: string;
}

async function fetchHealth(): Promise<Health> {
  const res = await fetch("/api/health");
  if (!res.ok) throw new Error(await readError(res));
  return res.json();
}

/** 后端健康状况。5 秒内复用缓存，不重复请求。 */
export function useHealth() {
  return useQuery({
    queryKey: ["health"],
    queryFn: fetchHealth,
    staleTime: 5_000,
    // 服务没起来时别一直重试，不然控制台会刷满报错
    retry: 1,
  });
}
// ── 会话（S5）─────────────────────────────────────────
// 这一组正好是 React Query 擅长的：查一次、缓存起来、改动后失效重取。
// 对比 useChatStream 里那段手写循环 —— 那里没有"缓存"可言。

async function fetchSessions(): Promise<SessionSummary[]> {
  const res = await fetch("/api/sessions");
  if (!res.ok) throw new Error(await readError(res));
  return res.json();
}

async function fetchSession(id: number): Promise<SessionDetail> {
  const res = await fetch(`/api/sessions/${id}`);
  if (!res.ok) throw new Error(await readError(res));
  return res.json();
}

/**
 * 停掉这个会话正在生成的回答。
 *
 * 为什么要单独一个请求：生成在后台跑，断开连接只是"不看了"，
 * 不会让它停下来。想真的停，必须显式告诉后端。
 *
 * 故意不处理返回值/错误：这是一次"尽力而为"的动作，
 * 就算请求失败，用户也已经不再看那个流了，不该弹错误。
 */
export async function cancelSession(id: number): Promise<void> {
  try {
    await fetch(`/api/sessions/${id}/cancel`, { method: "POST" });
  } catch {
    // 忽略：停不下来也不该影响界面
  }
}

/** 侧栏/历史页的会话列表。 */
export function useSessions() {
  return useQuery({
    queryKey: ["sessions"],
    queryFn: fetchSessions,
    // 会话随时可能被另一处改动（比如刚聊完），切页面回来要重新取
    staleTime: 0,
  });
}

/** 某个会话的详情。id 为空时不查（新会话还没有 id）。 */
export function useSession(id: number | undefined) {
  return useQuery({
    queryKey: ["session", id],
    queryFn: () => fetchSession(id as number),
    enabled: id !== undefined,

    // staleTime: 0 —— 每次进会话都重新读。
    //
    // 为什么不能吃全局的 30 秒缓存：回答是在**后台**生成的，
    // 你切走时库里只有提问，切回来如果直接读缓存，看到的就是
    // "只有提问、没有回答"的旧快照 —— 会以为回答丢了。
    staleTime: 0,

    // 后台还在生成就轮询，直到它不是 generating 为止。
    // 1.5 秒是个折中：再快是白查，再慢用户会觉得"卡住了"。
    refetchInterval: (query) =>
      query.state.data?.status === "generating" ? 1500 : false,
  });
}

/** 删除会话：成功后让列表失效，自动重取。 */
export function useDeleteSession() {
  const qc = useQueryClient();
  return useMutation({
    mutationFn: async (id: number) => {
      const res = await fetch(`/api/sessions/${id}`, { method: "DELETE" });
      if (!res.ok) throw new Error(await readError(res));
    },
    onSuccess: () => {
      // 不手动改缓存，直接标脏让它重取 —— 少一份"我猜服务器现在是什么样"的逻辑
      void qc.invalidateQueries({ queryKey: ["sessions"] });
    },
  });
}

/** 读响应体并翻译成一句人话。响应体读失败也不能让错误处理本身再崩一次。 */
async function readError(res: Response): Promise<string> {
  const body = await res.text().catch(() => "");
  return errorMessage(res.status, body);
}
