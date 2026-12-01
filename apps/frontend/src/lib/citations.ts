/**
 * 从 search_docs 的工具输出里解析"出处"。
 *
 * 为什么要做这件事：
 *   现在检索结果只在折叠的工具卡片里一闪而过，用户看不出
 *   "这句话到底来自哪篇笔记"。RAG 的价值有一半在可追溯 ——
 *   没有出处，模型说的和它编的，用户分不出来。
 *
 * 为什么是解析文本，而不是拿结构化字段：
 *   历史会话回放读的是库里存的那条 tool 消息，那里只有一段纯文本。
 *   要让出处变成结构化数据，就得给 messages 表加字段 ——
 *   这一步只做界面打磨，不值得动 schema。所以两边约定一个固定格式，
 *   由后端的 kb.py `_format()` 产出：
 *
 *       [1] step-08.md · 第八步：HTTP 加固 > 一句话总结
 *       限流 → 控制"同时有多少事在做"
 *       ...
 *
 * 代价要说清楚：**后端改了格式，这里会悄悄失效**（不报错，只是不显示出处）。
 * 所以后端那份测试锁住了格式，这里也拿真实样本测了。
 */

/** 一条出处。heading 是"章节路径"，可能带父级（用 > 连起来）。 */
export interface Citation {
  /** 出处在第几条（对应输出里的 [1] [2]…） */
  index: number;
  /** 文件名，如 step-08.md */
  source: string;
  /** 章节，如「八、HTTP 加固 > 一句话总结」 */
  heading: string;
}

/**
 * 匹配 `[1] step-08.md · 八、HTTP 加固 > 一句话总结`
 *
 * 文件名用 \S+ 是因为它不含空格；章节后面可能有空格，用 .* 全接住。
 * 注意用 ^ 锚定行首 —— 正文里出现的方括号不该被当做出处。
 */
const CITATION_LINE = /^\[(\d+)\]\s+(\S+)\s+·\s+(.+)$/;

/** 解析一段工具输出里的所有出处。解析不出来就返回空数组（不抛错）。 */
export function parseCitations(output: string): Citation[] {
  const out: Citation[] = [];
  for (const line of output.split("\n")) {
    // 不 trim：缩进的行多半是代码块里的内容，不该被当做出处
    const m = CITATION_LINE.exec(line);
    if (!m) continue;
    const [, idx, source, heading] = m;
    // 正则的捕获组一定是三个，但 TS 不知道（noUncheckedIndexedAccess），
    // 这里只是给类型收窄，不是真的在兜底
    if (idx === undefined || source === undefined || heading === undefined) continue;
    out.push({ index: Number(idx), source, heading: heading.trim() });
  }
  return out;
}

/**
 * 一次回答里可能调了多次 search_docs，把所有出处收集起来去重。
 *
 * 只统计 search_docs 且已经返回结果的 —— grep 的输出里也会有
 * 类似 `docs/step-08.md:22: ...` 的行，但那是搜索命中，不是出处。
 */
export function collectCitations(
  tools: { name: string; done: boolean; output: string }[],
): Citation[] {
  const seen = new Set<string>();
  const out: Citation[] = [];
  for (const t of tools) {
    if (t.name !== "search_docs" || !t.done) continue;
    for (const c of parseCitations(t.output)) {
      // 用不可见字符分隔，避免 "a-b" 和 "a" + "-b" 撞在一起
      const key = `${c.source}\u0000${c.heading}`;
      if (seen.has(key)) continue;
      seen.add(key);
      out.push(c);
    }
  }
  return out;
}

/** 按文件汇总：气泡下面一行就能看出"引用了哪几篇"。 */
export function groupBySource(citations: Citation[]): {
  source: string;
  headings: string[];
}[] {
  const map = new Map<string, string[]>();
  for (const c of citations) {
    const list = map.get(c.source) ?? [];
    if (!list.includes(c.heading)) list.push(c.heading);
    map.set(c.source, list);
  }
  return [...map.entries()].map(([source, headings]) => ({ source, headings }));
}