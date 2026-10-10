/** Context-bound, revision-aware artifact reads; preview/reveal revalidate on the server. */
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Eye, FolderOpen } from "lucide-react";
import { useEffect, useState } from "react";
import { Button } from "../../components/Button";
import type { ArtifactDto } from "../../contracts/api";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import { CodeBlock } from "../transcript/CodeBlock";
import { MarkdownMessage } from "../transcript/MarkdownMessage";
import type { JSX } from "react";

interface ArtifactsPanelProps { conversationId: string | null; requestId: string | null; artifactIds: string[]; }
export function ArtifactsPanel({ conversationId, requestId, artifactIds }: ArtifactsPanelProps): JSX.Element {
  const queryClient = useQueryClient();
  const context = `${conversationId}:${requestId}`;
  const [selection, setSelection] = useState<{ context: string; id: string } | null>(null);
  const selected = selection?.context === context ? selection.id : null;
  const artifacts = useQuery({
    queryKey: ["artifacts", requestId], enabled: conversationId !== null && requestId !== null,
    queryFn: ({ signal }) => conversationId === null || requestId === null ? { items: [] as ArtifactDto[] } : api.listArtifacts(conversationId, requestId, signal),
  });
  const ids = artifactIds.join(",");
  useEffect(() => { if (requestId !== null) void queryClient.invalidateQueries({ queryKey: ["artifacts", requestId] }); }, [ids, requestId, queryClient]);
  const artifact = artifacts.data?.items.find((item) => item.artifact_id === selected);
  const preview = useQuery({
    queryKey: ["artifact-preview", conversationId, requestId, selected, artifact?.revision],
    enabled: selected !== null && conversationId !== null && requestId !== null && artifact !== undefined,
    queryFn: ({ signal }) => api.previewArtifact(selected!, { conversation_id: conversationId!, request_id: requestId! }, signal),
  });
  const reveal = useMutation({
    mutationFn: (artifactId: string) => api.revealArtifact(artifactId, { conversation_id: conversationId!, request_id: requestId! }),
  });
  const items = artifacts.data?.items ?? [];
  return <section className="wb-panel" aria-label="工件">
    <h3 className="wb-panel-title">工件</h3>
    {artifacts.isPending && requestId && <p role="status" className="wb-hint">加载工件…</p>}
    {artifacts.isError && <p role="alert">工件读取失败：{errorMessage(artifacts.error)} <Button onClick={() => { void artifacts.refetch(); }}>重试</Button></p>}
    {!artifacts.isPending && !artifacts.isError && items.length === 0 && <p className="wb-hint">本轮还没有登记工件。</p>}
    <ul className="wb-artifact-list">{items.map((item) => <li key={item.artifact_id} data-selected={item.artifact_id === selected}>
      <button type="button" className="wb-artifact-select" onClick={() => setSelection(item.artifact_id === selected ? null : { context, id: item.artifact_id })} aria-expanded={item.artifact_id === selected}>
        <Eye size={14} aria-hidden /><span className="wb-artifact-name">{item.display_name}</span><span className="wb-badge">{item.target} · {item.kind}</span>
      </button>
      <Button variant="ghost" aria-label={`打开 ${item.display_name} 所在目录`} onClick={() => reveal.mutate(item.artifact_id)}><FolderOpen size={14} aria-hidden /></Button>
    </li>)}</ul>
    {preview.isFetching && selected && <p role="status" className="wb-hint">读取并核验预览…</p>}
    {preview.data && artifact && selected && <div className="wb-artifact-preview">
      <header><strong>{preview.data.display_name}</strong><span className="wb-hint">{preview.data.size_bytes} 字节 · 修订 {preview.data.revision}</span></header>
      {preview.data.truncated && <p role="status" className="wb-hint">内容过长已截断，不能以此预览判断完整验证结果。</p>}
      {artifact.kind === "report" && <p className="wb-hint">报告中的文件生成、语法、编译、执行和行为验证分别解读；未记录的阶段表示未确认。</p>}
      {artifact.kind === "report" && /\.md$/i.test(artifact.display_name) ? <>
        <MarkdownMessage text={preview.data.text} /><details><summary>查看报告原文</summary><CodeBlock code={preview.data.text} language="text" /></details>
      </> : <CodeBlock code={preview.data.text} language={/\.json$/i.test(artifact.display_name) ? "json" : artifact.kind === "report" ? "text" : artifact.target === "python" ? "python" : artifact.target === "c" ? "c" : "text"} />}
    </div>}
    {preview.isError && <p className="wb-error-text" role="alert">预览失败：{errorMessage(preview.error)}</p>}
    {reveal.isError && <p className="wb-error-text" role="alert">打开目录失败：{errorMessage(reveal.error)}</p>}
  </section>;
}
