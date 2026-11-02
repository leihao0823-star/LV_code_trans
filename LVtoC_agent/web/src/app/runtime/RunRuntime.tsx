/** React lifetime adapter for the application-owned run controller. */
import { useQueryClient, type QueryClient } from "@tanstack/react-query";
import { useEffect } from "react";
import { useSessionStore } from "../../stores/session";
import { RunRuntimeController } from "./RunRuntimeController";

// Retain the established import surface for existing consumers.
export { RunRuntimeController, MAX_RUN_STREAMS, historyContainsTail, sleepAbortable } from "./RunRuntimeController";
export type { RunRuntimeDependencies } from "./RunRuntimeController";

const runtimes = new WeakMap<QueryClient, RunRuntimeController>();

/** No UI and no credentials: mount once inside the authenticated Query provider. */
export function RunRuntime(): null {
  const queryClient = useQueryClient();
  const phase = useSessionStore((state) => state.phase);
  useEffect(() => {
    if (phase !== "ready") return;
    let runtime = runtimes.get(queryClient);
    if (runtime === undefined) {
      runtime = new RunRuntimeController(queryClient);
      runtimes.set(queryClient, runtime);
    }
    runtime.start();
    return () => runtime.stop();
  }, [phase, queryClient]);
  return null;
}
