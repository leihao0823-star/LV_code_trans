/** Presentation only: protocol tool names and phases remain unchanged. */
const activities: Record<string, { label: string; active: string }> = {
  inspect_vi: { label: "VI 解析", active: "正在解析 VI…" },
  read_vi: { label: "VI 解析", active: "正在解析 VI…" },
  inspect_vi_folder: { label: "文件夹 VI 解析", active: "正在解析文件夹中的 VI…" },
  inspect_vi_batch: { label: "批量 VI 解析", active: "正在批量解析 VI…" },
  read_vi_section: { label: "VI 内容读取", active: "正在读取 VI 内容…" },
  subvi_agent_analysis: { label: "VI 逻辑分析", active: "正在分析 VI 逻辑…" },
  convert_vi: { label: "VI 转换", active: "正在转换 VI…" },
  convert_vi_folder: { label: "文件夹 VI 转换", active: "正在转换文件夹中的 VI…" },
  convert_vi_batch: { label: "批量 VI 转换", active: "正在批量转换 VI…" },
};

const inspectionNoteLabels = new Map([
  ["开始解析", "待读取"],
  ["开始批量解析", "待读取"],
  ["开始解析目录", "待读取"],
  ["已取得框图", "读取"],
  ["未取得框图", "未正常读取"],
]);

export function progressNoteLabel(note: string): string {
  const separator = note.indexOf(" · ");
  if (separator < 0) return note;
  const label = inspectionNoteLabels.get(note.slice(0, separator));
  return label ? label + note.slice(separator) : note;
}

export function activityLabel(name: string, active = false): string {
  const activity = activities[name];
  return activity ? (active ? activity.active : activity.label) : (active ? "正在处理…" : "操作");
}

export function runStatusLabel(status: string): string {
  const labels: Record<string, string> = {
    preparing: "准备中", queued: "排队中", running: "正在回复", canceling: "正在取消",
    awaiting_approval: "等待审批", completed: "已完成", failed: "运行失败", interrupted: "运行中断", canceled: "已取消",
  };
  return labels[status] ?? status;
}

export function activityPhase(phase: string, fallback = "正在处理…"): string {
  const labels: Record<string, string> = {
    run: "正在处理…", extract: "正在读取 VI 内容…", parse: "正在解析 VI…", parsing: "正在解析 VI…",
    planning: "正在准备本轮请求…", reuse_vi: "正在载入已有 VI 解析结果…",
    recursive: "主 VI 已读取，正在分析调用关系…", read_subvi: "正在读取子 VI…",
    parse_tree: "正在整理 VI 调用树…", analyze_subvi: "正在分析 VI 逻辑…",
    analyzing: "正在分析已读取的材料…", responding: "正在生成回复…",
    generate: "正在生成代码…", optimizing: "正在优化…", reviewing: "正在检查结果…",
    graph_read: "正在读取 VI 及依赖…", graph_ready: "已整理 VI 调用树",
    graph_naming: "正在整理变量命名建议…", graph_emit: "正在生成并检查代码…",
    graph_register: "正在汇总结果并登记工件…",
    degraded: "已结束 · 结果或验证待确认", canceled: "已取消", failed: "失败",
  };
  return labels[phase] ?? fallback;
}
