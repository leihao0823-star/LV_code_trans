/** Presentation of a bounded report snapshot, never an access/publication grant. */
import { useMemo } from "react";
import { deliveryAction } from "./deliveryActions";
import type { JSX } from "react";

interface Unit {
  status: "published" | "blocked" | "export_failed";
  target: "python" | "c";
  component_id: string;
  reasons: string[];
  publication_ref: string;
  artifact_ids: string[];
}
interface Report {
  delivery_status: "published" | "partial" | "blocked";
  units: Unit[];
}
const record = (value: unknown): value is Record<string, unknown> =>
  typeof value === "object" && value !== null && !Array.isArray(value);
const strings = (value: unknown): value is string[] =>
  Array.isArray(value) && value.every((item: unknown) => typeof item === "string");

function readReport(text: string, truncated: boolean): Report | null {
  if (truncated) return null;
  let value: unknown;
  try { value = JSON.parse(text); } catch { return null; }
  if (!record(value) || value["schema"] !== "published-delivery-report-v1" ||
      typeof value["status"] !== "string" || !strings(value["artifact_ids"]) ||
      !Array.isArray(value["units"]) || typeof value["delivery_status"] !== "string" ||
      !["published", "partial", "blocked"].includes(value["delivery_status"])) return null;
  const units: Unit[] = [];
  const keys = new Set<string>();
  for (const unit of value["units"] as unknown[]) {
    if (!record(unit) || typeof unit["status"] !== "string" || !["published", "blocked", "export_failed"].includes(unit["status"]) ||
        (unit["target"] !== "python" && unit["target"] !== "c") ||
        typeof unit["component_id"] !== "string" || !unit["component_id"] ||
        !strings(unit["reasons"]) || !strings(unit["artifact_ids"]) || typeof unit["publication_ref"] !== "string") return null;
    const key = JSON.stringify([unit["target"], unit["component_id"]]);
    if (keys.has(key)) return null;
    keys.add(key);
    if (unit["status"] === "published" && (!unit["publication_ref"] || !unit["artifact_ids"].length || unit["reasons"].length)) return null;
    if (unit["status"] === "blocked" && unit["artifact_ids"].length) return null;
    units.push(unit as unknown as Unit);
  }
  const published = units.filter((unit) => unit.status === "published").length;
  const status = value["delivery_status"] as Report["delivery_status"];
  if ((status === "published" && (!units.length || published !== units.length)) ||
      (status === "partial" && !published) || (status === "blocked" && published)) return null;
  const artifacts = units.flatMap((unit) => unit.artifact_ids);
  const reportedArtifacts = value["artifact_ids"];
  if (artifacts.length !== reportedArtifacts.length ||
      artifacts.some((id, index) => id !== reportedArtifacts[index])) return null;
  return { delivery_status: status, units };
}

const states = { published: "报告记录已交付", partial: "部分交付", blocked: "交付受阻", export_failed: "导出失败" };


export function DeliveryReportSummary({ text, truncated }: { text: string; truncated: boolean }): JSX.Element | null {
  const report = useMemo(() => readReport(text, truncated), [text, truncated]);
  if (report === null) return null;
  return <section className="wb-report-section" aria-label="交付摘要">
    <h4>{states[report.delivery_status]}</h4>
    <p className="wb-hint">这是报告生成时的记录；当前可访问工件仍须重新核验。运行完成不代表各目标验证完成。</p>
    {report.units.length === 0 && <p>尚无组件交付记录。</p>}
    <ul>{report.units.slice(0, 50).map((unit) => <li key={JSON.stringify([unit.target, unit.component_id])}>
      <strong>{unit.target === "python" ? "Python" : "C"} · {unit.component_id}</strong>
      <p>交付：{states[unit.status]}；工件：{unit.artifact_ids.length} 项</p>
      <p className="wb-hint">生成、静态检查、编译、实际执行、行为比较：此报告未单独记录各阶段结果。</p>
      {unit.reasons.length > 0 && <ul>{unit.reasons.slice(0, 20).map((reason, index) =>
        <li key={`${index}:${reason}`}>{deliveryAction(reason)}（{reason}）</li>)}</ul>}
      {unit.reasons.length > 20 && <p>其余 {unit.reasons.length - 20} 条原因见报告原文。</p>}
    </li>)}</ul>
    {report.units.length > 50 && <p>其余 {report.units.length - 50} 个组件见报告原文；上方并非全部组件。</p>}
  </section>;
}
