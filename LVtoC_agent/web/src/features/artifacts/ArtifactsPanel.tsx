/**
 * 工件面板（§8/§9.2）：活跃 run 的工件列表 + 预览（截断提示）+
 * reveal（打开所在目录，D5 前后端未接线时如实报错）。
 * artifact.updated 事件经 runs store 的 artifact_ids 促发刷新。
 */

import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { Eye, FolderOpen } from "lucide-react";
import { useState } from "react";
import { Button } from "../../components/Button";
import type { ArtifactDto } from "../../contracts/api";
import { api } from "../../transport/client";
import { errorMessage } from "../../transport/errors";
import type { JSX } from "react";

interface ArtifactsPanelProps {
  conversationId: string | null;
  requestId: string | null;
  artifactIds: string[];
}

export function ArtifactsPanel({
  conversationId,
  requestId,
  artifactIds,
}: ArtifactsPanelProps): JSX.Element {
  const queryClient = useQueryClient();
  const [selected, setSelected] = useState<string | null>(null);

  const artifacts = useQuery({
    queryKey: ["artifacts", requestId],
    enabled: conversationId !== null && requestId !== null,
    queryFn: ({ signal }) => {
      if (conversationId === null || requestId === null) {
        return { items: [] as ArtifactDto[] };
      }
      return api.listArtifacts(conversationId, requestId, signal);
    },
  });

  // SSE artifact_ids 增长 → 重新拉取列表
  const knownCount = artifactIds.length;
  const [seenCount, setSeenCount] = useState(knownCount);
  if (knownCount !== seenCount) {
    setSeenCount(knownCount);
    void queryClient.invalidateQueries({ queryKey: ["artifacts", requestId] });
  }

  const preview = useQuery({
    queryKey: ["artifact-preview", selected],
    enabled:
      selected !== null &&
      conversationId !== null &&
      requestId !== null &&
      artifacts.data?.items.some((item) => item.artifact_id === selected) === true,
    queryFn: ({ signal }) => {
      if (selected === null || conversationId === null || requestId === null) {
        throw new Error("缺少上下文");
      }
      return api.previewArtifact(selected, { conversation_id: conversationId, request_id: requestId }, signal);
    },
  });

  const reveal = useMutation({
    mutationFn: (artifactId: string) => {
      if (conversationId === null || requestId === null) {
        throw new Error("缺少上下文");
      }
      return api.revealArtifact(artifactId, {
        conversation_id: conversationId,
        request_id: requestId,
      });
    },
  });

  const items = artifacts.data?.items ?? [];

  return (
    <section className="wb-panel" aria-label="工件">
      <h3 className="wb-panel-title">工件</h3>
      {items.length === 0 && <p className="wb-hint">本轮还没有产出工件。</p>}
      <ul className="wb-artifact-list">
        {items.map((artifact) => (
          <li key={artifact.artifact_id} data-selected={artifact.artifact_id === selected}>
            <button
              type="button"
              className="wb-artifact-select"
              onClick={() => {
                setSelected(artifact.artifact_id === selected ? null : artifact.artifact_id);
              }}
              aria-expanded={artifact.artifact_id === selected}
            >
              <Eye size={14} aria-hidden />
              <span className="wb-artifact-name">{artifact.display_name}</span>
              <span className="wb-badge">{artifact.kind}</span>
            </button>
            <Button
              variant="ghost"
              aria-label={"打开 ".concat(artifact.display_name, " 所在目录")}
              onClick={() => {
                reveal.mutate(artifact.artifact_id);
              }}
            >
              <FolderOpen size={14} aria-hidden />
            </Button>
          </li>
        ))}
      </ul>
      {preview.data !== undefined && selected !== null && (
        <div className="wb-artifact-preview">
          <header>
            <strong>{preview.data.display_name}</strong>
            <span className="wb-hint">
              {preview.data.size_bytes} 字节 · 修订 {preview.data.revision}
            </span>
          </header>
          {preview.data.truncated && (
            <p className="wb-hint">内容过长已截断，完整内容请在本地打开。</p>
          )}
          <pre className="wb-code-block wb-code-plain" tabIndex={0}>
            <code>{preview.data.text}</code>
          </pre>
        </div>
      )}
      {preview.isError && (
        <p className="wb-error-text" role="alert">
          预览失败：{errorMessage(preview.error)}
        </p>
      )}
      {reveal.isError && (
        <p className="wb-error-text" role="alert">
          打开目录失败：{errorMessage(reveal.error)}
        </p>
      )}
    </section>
  );
}
