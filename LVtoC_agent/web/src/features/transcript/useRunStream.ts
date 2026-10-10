/** Compatibility registration hook. Subscription lifetime belongs to RunRuntime, not a view. */
import { useEffect } from "react";
import { useRunsStore } from "../../stores/runs";

export function useRunStream(conversationId: string | null, requestId: string | null): void {
  useEffect(() => {
    if (conversationId !== null && requestId !== null) {
      useRunsStore.getState().beginTail(conversationId, requestId);
    }
    // No cleanup: navigation must not unsubscribe or cancel a running request.
  }, [conversationId, requestId]);
}
