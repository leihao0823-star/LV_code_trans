import { fireEvent, render, screen, waitFor } from "@testing-library/react";
import { QueryClient, QueryClientProvider } from "@tanstack/react-query";
import { http, HttpResponse } from "msw";
import { describe, expect, it } from "vitest";
import { StageRetryPanel } from "../../src/features/artifacts/StageRetryPanel";
import { responses } from "../../src/contracts/responses";
import { API, server } from "./msw";
import type { StageChoiceDto } from "../../src/contracts/api";

const choice = (): StageChoiceDto => ({ ticket: "ticket-a", stage: "semantic", recipe: "semantic",
  status: "waiting", can_submit: true, reason: "", effects_applied: false, published: false });
const route = `${API}/conversations/:id/runs/:requestId/stage-selections`;
function panel(): void {
  render(<QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>
    <StageRetryPanel conversationId="conv-a" requestId="run-a" />
  </QueryClientProvider>);
}

describe("live stage choices", () => {
  it("binds the selected ticket and prevents duplicate execution clicks", async () => {
    let item = choice();
    const posts: unknown[] = [];
    server.use(http.get(route, () => HttpResponse.json({ conversation_id: "conv-a", request_id: "run-a", items: [item], wait_seconds: 60 })),
      http.post(route, async ({ request, params }) => {
        expect(params.id).toBe("conv-a"); expect(params.requestId).toBe("run-a");
        const body = await request.json() as { ticket: string; idempotency_key: string };
        expect(body.ticket).toBe("ticket-a"); expect(body.idempotency_key.length).toBeGreaterThan(0);
        posts.push(body);
        item = { ...item, status: "recovered", can_submit: false };
        return HttpResponse.json(item);
      }));
    panel();
    const button = await screen.findByRole("button", { name: "重试所选阶段：语义" });
    fireEvent.click(button); fireEvent.click(button);
    await waitFor(() => expect(screen.getByText(/选定阶段已恢复/)).toBeInTheDocument());
    expect(posts).toHaveLength(1);
    expect(screen.getByRole("button", { name: "重试所选阶段：语义" })).toBeDisabled();
    expect(screen.getByText(/不代表工件已发布/)).toBeInTheDocument();
  });

  it.each(["rejected", "expired", "cancelled", "queued", "executing"] as const)("disables unavailable state %s", async (status) => {
    server.use(http.get(route, () => HttpResponse.json({ conversation_id: "conv-a", request_id: "run-a",
      items: [{ ...choice(), status, can_submit: false }], wait_seconds: 60 })));
    panel();
    expect(await screen.findByRole("button", { name: "重试所选阶段：语义" })).toBeDisabled();
  });

  it("rejects a response from another run", async () => {
    server.use(http.get(route, () => HttpResponse.json({ conversation_id: "conv-a", request_id: "other",
      items: [choice()], wait_seconds: 60 })));
    panel();
    expect(await screen.findByRole("alert")).toHaveTextContent("阶段材料读取失败");
    expect(screen.queryByRole("button", { name: "重试所选阶段：语义" })).not.toBeInTheDocument();
  });

  it("keeps one idempotency key across an uncertain transport retry", async () => {
    const keys: string[] = [];
    server.use(http.get(route, () => HttpResponse.json({ conversation_id: "conv-a", request_id: "run-a", items: [choice()], wait_seconds: 60 })),
      http.post(route, async ({ request }) => {
        const body = await request.json() as { idempotency_key: string };
        keys.push(body.idempotency_key);
        return HttpResponse.error();
      }));
    panel();
    fireEvent.click(await screen.findByRole("button", { name: "重试所选阶段：语义" }));
    await screen.findByText(/阶段选择未确认/);
    await waitFor(() => expect(screen.getByRole("button", { name: "重试所选阶段：语义" })).toBeEnabled());
    fireEvent.click(screen.getByRole("button", { name: "重试所选阶段：语义" }));
    await waitFor(() => expect(keys).toHaveLength(2));
    expect(keys[0]).toBe(keys[1]);
  });

  it("never interprets inconsistent availability or publication as permission", () => {
    expect(() => responses.stageChoice.decode({ ...choice(), status: "expired" })).toThrow();
    expect(() => responses.stageChoice.decode({ ...choice(), published: true })).toThrow();
    expect(() => responses.stageChoices.decode({ conversation_id: "a", request_id: "b", items: [choice(), choice()], wait_seconds: 60 })).toThrow();
  });
});
