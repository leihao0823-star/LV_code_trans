import { useQuery, useQueryClient } from "@tanstack/react-query";
import { useEffect, useState, type JSX } from "react";
import { HardDrive, SlidersHorizontal } from "lucide-react";
import { Button } from "../../components/Button";
import type { StoragePolicyDto } from "../../contracts/api";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";

const MIB = 1024 * 1024;
const labels = { active: "正在使用", cache: "可回收缓存", retained: "已保留结果", orphan: "中断任务保护", deleting: "等待回收" };
const size = (bytes: number) => `${(bytes / MIB).toFixed(2)} MiB`;

export function StorageSettings({ active, onGuard }: {
  active: boolean; onGuard: (dirty: boolean, busy: boolean) => void;
}): JSX.Element {
  const client = useQueryClient();
  const query = useQuery({ queryKey: ["storage"], enabled: active, queryFn: ({ signal }) => api.getStorage(signal) });
  const [draft, setDraft] = useState<{ policy: StoragePolicyDto; revision: number } | null>(null);
  const [busy, setBusy] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  useEffect(() => { onGuard(draft !== null, busy); }, [draft, busy, onGuard]);
  const policy = draft?.policy ?? query.data?.policy;
  const stale = draft !== null && query.data !== undefined && draft.revision !== query.data.revision;
  const change = (field: keyof StoragePolicyDto, value: number) => {
    if (query.data && policy) setDraft({ revision: draft?.revision ?? query.data.revision, policy: { ...policy, [field]: value } });
  };
  const save = async () => {
    if (!draft) return;
    setBusy(true); setError(""); setNotice("");
    try {
      const result = await api.updateStorage(draft.policy, draft.revision);
      client.setQueryData(["storage"], result); setDraft(null); setNotice("存储配置已保存，空闲时按新配置自动回收。");
    } catch (failure) { setError(errorMessage(failure)); void query.refetch(); }
    finally { setBusy(false); }
  };
  const clean = async () => {
    setBusy(true); setError(""); setNotice("");
    try {
      const result = await api.cleanStorage();
      setNotice(`已释放 ${size(result.freed_bytes)}，${result.freed_files} 个文件。${result.pending ? "剩余回收将在任务空闲后继续。" : ""}${result.skipped_units ? ` ${result.skipped_units} 组文件仍在使用，释放后再回收。` : ""}${result.failed_units ? ` ${result.failed_units} 组文件暂时无法回收。` : ""}`);
      await query.refetch();
      await client.invalidateQueries({ queryKey: ["artifacts"] });
    } catch (failure) { setError(errorMessage(failure)); }
    finally { setBusy(false); }
  };
  const totalBytes = Object.keys(labels).reduce((sum, key) => sum + (query.data?.groups[key]?.bytes ?? 0), 0);
  return <section aria-labelledby="settings-storage">
    <section className="wb-settings-card"><div className="wb-connection-heading"><div><h2 id="settings-storage"><HardDrive size={17} aria-hidden />受管文件占用</h2>
      {query.data && <strong className="wb-storage-total">{size(totalBytes)}</strong>}</div>
      <Button disabled={busy} onClick={() => { void query.refetch(); }}>刷新占用</Button></div>
    <p className="wb-hint">解析、转换任务优先；缓存文件在任务空闲后回收。聊天记录、密钥、历史产物与已保留结果不会随缓存清理删除。</p>
    {query.isPending && <p role="status">正在读取占用…</p>}
    {query.isError && <p role="alert">{errorMessage(query.error)} <Button onClick={() => { void query.refetch(); }}>重试</Button></p>}
    {query.data && <div className="wb-storage-meter" aria-hidden>{Object.keys(labels).map((key) =>
      <span key={key} data-group={key} style={{ flexGrow: query.data.groups[key]?.bytes ?? 0 }} />)}</div>}
    {query.data && <dl className="wb-storage-facts">{Object.entries(labels).map(([key, label]) => {
      const group = query.data.groups[key as keyof typeof labels] ?? { bytes: 0, files: 0 };
      return <div key={key} data-group={key}><dt>{label}</dt><dd>{size(group.bytes)} · {group.files} 个文件</dd></div>;
    })}</dl>}
    {query.data?.cleanup_failed && <p role="status">部分文件暂时无法回收，后台会继续重试；可先关闭占用文件的程序。</p>}
    <Button disabled={busy || !query.data || draft !== null} onClick={() => { void clean(); }}>清理解析缓存</Button>
    </section>
    {policy && <form className="wb-settings-card" onSubmit={(event) => { event.preventDefault(); void save(); }}>
      <h3><SlidersHorizontal size={17} aria-hidden />缓存策略</h3><div className="wb-quota-grid">
      <label className="wb-settings-field">缓存容量上限（MiB）<input type="number" min="1" step="1" required disabled={busy}
        value={policy.cache_max_bytes / MIB} onChange={(event) => change("cache_max_bytes", Number(event.target.value) * MIB)} /></label>
      <label className="wb-settings-field">缓存文件数上限<input type="number" min="1" step="1" required disabled={busy}
        value={policy.cache_max_files} onChange={(event) => change("cache_max_files", Number(event.target.value))} /></label>
      <label className="wb-settings-field">缓存保留天数<input type="number" min="1" step="1" required disabled={busy}
        value={policy.cache_ttl_seconds / 86400} onChange={(event) => change("cache_ttl_seconds", Number(event.target.value) * 86400)} /></label>
      </div>
      <details><summary>任务空间限制</summary><div className="wb-quota-grid">
        <label className="wb-settings-field">单次任务容量上限（MiB）<input type="number" min="1" step="1" required disabled={busy}
          value={policy.workspace_max_bytes / MIB} onChange={(event) => change("workspace_max_bytes", Number(event.target.value) * MIB)} /></label>
        <label className="wb-settings-field">单次任务文件数上限<input type="number" min="1" step="1" required disabled={busy}
          value={policy.workspace_max_files} onChange={(event) => change("workspace_max_files", Number(event.target.value))} /></label>
        <label className="wb-settings-field">并行任务容量总上限（MiB）<input type="number" min="1" step="1" required disabled={busy}
          value={policy.active_max_bytes / MIB} onChange={(event) => change("active_max_bytes", Number(event.target.value) * MIB)} /></label>
        </div><p className="wb-hint">单次上限不能超过并行总上限。仍被实际任务占用的文件会保留，空间不足时停止新增写入。</p>
      </details>
      {stale && <p role="alert">配置已在其他位置更新，请放弃本地修改后重新编辑。</p>}
      <div className="wb-settings-actions"><Button type="submit" variant="primary" disabled={busy || draft === null || stale}>保存存储配置</Button>
        <Button type="button" disabled={busy || draft === null} onClick={() => setDraft(null)}>放弃修改</Button></div>
    </form>}
    <p className="wb-hint">缓存过期后可重新解析。在工件中选择“保留本轮结果”可长期保留同轮文件；取消保留后将按缓存规则回收。占用统计仅包含新版本接管的运行文件。</p>
    {notice && <p role="status">{notice}</p>}{error && <p role="alert">{error}</p>}
  </section>;
}
