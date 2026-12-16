import { useMutation, useQueryClient } from "@tanstack/react-query";
import { ArrowRight, Cable, Code2, GitFork, Plus } from "lucide-react";
import type { JSX } from "react";
import { WorkspaceHeader } from "../components/WorkspaceHeader";
import { Button } from "../components/Button";
import { composerController, useComposerStore } from "../features/composer/ComposerController";
import { useUiStore } from "../stores/ui";
import { api } from "../transport/client";
import { errorMessage } from "../transport/errors";

const tasks = [
  { Icon: GitFork, title: "分析 VI 逻辑", hint: "梳理主线、处理阶段与输出", prompt: "分析这个 VI 的逻辑" },
  { Icon: Cable, title: "逐帧追踪", hint: "查看输入、转换与写入顺序", prompt: "逐帧说明读哪些输入、做哪些转换、最后写到哪里" },
  { Icon: Code2, title: "转换为 Python", hint: "从 VI 生成 Python 源码", prompt: "将这个 VI 转换为 Python" },
];

function SignalDiagram(): JSX.Element {
  return <svg className="wb-signal" viewBox="0 0 320 178" fill="none" stroke="currentColor"
    strokeWidth="1.8" strokeLinejoin="round" strokeLinecap="round" aria-hidden="true">
    <path d="M74 43h17q10 0 10 10v13q0 10 10 10h17M74 137h17q10 0 10-10v-14q0-10 10-10h17M203 76h15q10 0 10-10V53q0-10 10-10h10M203 103h15q10 0 10 10v14q0 10 10 10h10" opacity=".7" />
    <g fill="var(--surface-panel)" stroke="var(--border-strong)">
      <rect x="8" y="16" width="66" height="54" rx="10"/><rect x="8" y="110" width="66" height="54" rx="10"/>
      <rect x="248" y="16" width="64" height="54" rx="10"/><rect x="248" y="110" width="64" height="54" rx="10"/>
    </g>
    <path strokeWidth="2.6" d="M20 44q5-24 12 0t12 0t12 0q3 12 6 8M20 143h7v-15h13v15h12v-15h9" />
    <rect x="127" y="50" width="76" height="78" rx="17" fill="currentColor" />
    <path d="M139 92h13l8-22 11 38 7-16h13" stroke="var(--action-primary-text)" strokeWidth="3.8"/>
    <path d="M264 54v-9m10 9V34m11 20V41m10 13V29" stroke="var(--status-success)" strokeWidth="5"/>
    <path d="m271 128-9 9 9 9m17-18 9 9-9 9m-5-22-7 26" strokeWidth="2.6"/>
    <g fill="var(--surface-panel)">{[76,103].map((y) =>
      <g key={y}><circle cx="127" cy={y} r="4" /><circle cx="203" cy={y} r="4" /></g>)}</g>
  </svg>;
}

function TaskChoices({ choose, disabled }: { choose: (prompt: string) => void; disabled: boolean }): JSX.Element {
  return <div className="wb-task-options" role="group" aria-label="任务模板">
    {tasks.map(({ Icon, title, hint, prompt }) => <button key={title} type="button" disabled={disabled}
      onClick={() => choose(prompt)}>
      <Icon size={20} aria-hidden /><strong>{title}</strong><span>{hint}</span><ArrowRight size={16} aria-hidden />
    </button>)}
  </div>;
}

export function ConversationStart({ id }: { id: string }): JSX.Element {
  const entry = useComposerStore((state) => state.entries[id]);
  return <section className="wb-task-start wb-conversation-start">
    <h2>想从哪里开始？</h2>
    <p>{entry?.text ? "可在下方添加 VI 附件，确认问题后发送。" : "选择任务填入草稿，或直接在下方提问。"}</p>
    {!entry?.text && <TaskChoices disabled={!entry} choose={(prompt) => {
      if (useComposerStore.getState().entries[id]?.text === "") composerController.edit(id, prompt);
    }} />}
  </section>;
}

export function TaskStart(): JSX.Element {
  const cache = useQueryClient();
  const start = useMutation({
    mutationFn: async (prompt: string) => ({ created: await api.createConversation({}), prompt }),
    onSuccess: ({ created, prompt }) => {
      void cache.invalidateQueries({ queryKey: ["conversations"] });
      const ui = useUiStore.getState();
      if (ui.page !== "workspace" || ui.selectedConversationId !== null) return;
      ui.selectConversation(created.id);
      if (prompt) {
        void cache.fetchQuery({
          queryKey: ["conversation", created.id],
          queryFn: ({ signal }) => api.getConversation(created.id, signal),
        }).then((detail) => {
          if (detail.id !== created.id || useUiStore.getState().selectedConversationId !== created.id) return;
          composerController.hydrate(detail);
          if (useComposerStore.getState().entries[created.id]?.text === "") composerController.edit(created.id, prompt);
        }).catch(() => { /* ConversationView owns query errors and retry. */ });
      }
    },
  });
  return <main className="wb-main wb-start-page">
    <WorkspaceHeader title="工作台" />
    <div className="wb-start-scroll">
      <section className="wb-task-start">
        <div className="wb-start-banner">
          <div><h2>从一个 VI 开始</h2>
            <p>梳理数据流、追踪接线或生成代码。</p>
            <Button variant="primary" disabled={start.isPending} onClick={() => start.mutate("")}>
              <Plus size={16} aria-hidden />创建空白对话
            </Button>
          </div>
          <SignalDiagram />
        </div>
        <h3>选择任务</h3>
        <p>模板会填入草稿，添加附件后再发送。</p>
        <TaskChoices disabled={start.isPending} choose={(prompt) => start.mutate(prompt)} />
        {start.isError && <p role="alert" className="wb-error-text">创建失败，{errorMessage(start.error)}</p>}
      </section>
    </div>
  </main>;
}
