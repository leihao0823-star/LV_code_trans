import { useInfiniteQuery } from "@tanstack/react-query";
import { api } from "../transport/client";
import { captureRunDiscovery } from "../stores/runs";

export const workbenchKeys = {
  conversations: ["conversations"] as const,
  conversation: (id: string) => ["conversation", id] as const,
  messages: (id: string) => ["messages", id] as const,
  run: (conversationId: string, requestId: string | null) => ["run", conversationId, requestId] as const,
  approvals: (requestId: string | null) => ["approvals", requestId] as const,
  artifacts: (requestId: string | null) => ["artifacts", requestId] as const,
};

export function useConversations() {
  return useInfiniteQuery({
    queryKey: workbenchKeys.conversations,
    initialPageParam: null as string | null,
    queryFn: async ({ pageParam, signal }) => {
      const discover = captureRunDiscovery();
      const page = await api.listConversations({ cursor: pageParam, limit: 50 }, signal);
      if (!signal.aborted) for (const item of page.items) {
        if (item.active_run) discover(item.id, item.active_run.request_id);
      }
      return page;
    },
    getNextPageParam: (page) => page.next_cursor ?? undefined,
    refetchInterval: () => document.visibilityState === "visible" ? 10_000 : false,
  });
}

export function useMessages(conversationId: string) {
  return useInfiniteQuery({
    queryKey: workbenchKeys.messages(conversationId),
    initialPageParam: null as number | null,
    queryFn: ({ pageParam, signal }) => api.listMessages(conversationId,
      pageParam === null ? { latest: true, limit: 100 } : { before_ordinal: pageParam, limit: 100 }, signal),
    getNextPageParam: (page) => page.next_before_ordinal ?? undefined,
  });
}
