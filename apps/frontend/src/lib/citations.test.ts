/**
 * 出处解析的测试。
 *
 * 这里的样本是**真的**：从 `--ask` 的实际输出里抄的，不是编的。
 * 因为这段代码的全部风险就在于"后端哪天改了格式"，
 * 用编的样本测等于自己骗自己。
 */
import { describe, expect, it } from "vitest";
import { collectCitations, groupBySource, parseCitations } from "./citations";

const REAL_OUTPUT = `[1] step-08.md · 第八步：HTTP 加固（限流 / 超时 / 取消传播） > 一句话总结
\`\`\`
限流  → 控制"同时有多少事在做"
超时  → 控制"一件事最多做多久"
\`\`\`

[2] step-07.md · 第七步：上下文裁剪（L1 滑动窗口） > 为什么不做摘要
L2 听起来更聪明，但要额外调一次模型。

引用这些内容时，请注明出处（文件名 + 章节名）。`;

describe("parseCitations", () => {
  it("解析真实输出里的每一条出处", () => {
    const cites = parseCitations(REAL_OUTPUT);
    const [first, second] = cites;

    // 2 条正好 —— 多一条说明把正文/脚注里的东西也当出处了
    expect(cites).toHaveLength(2);
    expect(first).toEqual({
      index: 1,
      source: "step-08.md",
      heading: "第八步：HTTP 加固（限流 / 超时 / 取消传播） > 一句话总结",
    });
    expect(second?.source).toBe("step-07.md");
  });

  it("章节名里再出现 · 也不会被截断", () => {
    const [only] = parseCitations("[3] a.md · 第一部分 · 再一个点");
    expect(only?.heading).toBe("第一部分 · 再一个点");
  });

  it("不在行首的方括号不当出处", () => {
    // 正文里常出现 "[1]" 这种引用，不能误判
    expect(parseCitations("正如 [1] 所说，这里应该看第二段。")).toEqual([]);
    // 代码块里缩进的行也不算
    expect(parseCitations("    [1] fake.md · 假章节")).toEqual([]);
  });

  it("输出格式不对时返回空数组，不抛错", () => {
    expect(parseCitations("")).toEqual([]);
    expect(parseCitations("错误：知识库暂时不可用")).toEqual([]);
    expect(parseCitations("4 条匹配（扫描 135 个文件）：\ndocs/step-08.md:22: 限流")).toEqual(
      [],
    );
  });
});

describe("collectCitations", () => {
  const done = (name: string, output: string) => ({ name, done: true, output });

  it("只统计 search_docs，grep 的命中也像文件路径但不是出处", () => {
    const cites = collectCitations([
      done("search_docs", REAL_OUTPUT),
      done("grep", "docs/step-08.md:22: 限流、超时"),
      // 还没返回结果的调用要跳过
      { name: "search_docs", done: false, output: "" },
    ]);

    expect(cites.map((c) => c.source)).toEqual(["step-08.md", "step-07.md"]);
  });

  it("多次检索到同一段时去重", () => {
    const cites = collectCitations([
      done("search_docs", "[1] step-08.md · 同一章节"),
      done("search_docs", "[2] step-08.md · 同一章节"),
    ]);

    expect(cites).toHaveLength(1);
  });
});

describe("groupBySource", () => {
  it("同一个文件的多段章节合并成一行", () => {
    const groups = groupBySource([
      { index: 1, source: "step-08.md", heading: "一、限流" },
      { index: 2, source: "step-08.md", heading: "二、超时" },
      { index: 3, source: "step-07.md", heading: "为什么不做摘要" },
    ]);

    expect(groups).toEqual([
      { source: "step-08.md", headings: ["一、限流", "二、超时"] },
      { source: "step-07.md", headings: ["为什么不做摘要"] },
    ]);
  });

  it("没有出处时返回空数组", () => {
    expect(groupBySource([])).toEqual([]);
  });
});