import { useQuery } from "@tanstack/react-query";
import { useRef, useState, type RefObject, type JSX } from "react";
import { WandSparkles } from "lucide-react";
import { Popover, SelectionItem } from "../../components/Popover";
import { Button } from "../../components/Button";
import { api } from "../../transport/client";
import { composerController, useComposerStore } from "./ComposerController";

const NO_SKILLS: string[] = [];

export function SkillControls({ conversationId, triggerRef }: { conversationId: string; triggerRef?: RefObject<HTMLButtonElement | null> }): JSX.Element {
  const localAnchor = useRef<HTMLButtonElement>(null); const anchor = triggerRef ?? localAnchor;
  const [open, setOpen] = useState(false); const [search, setSearch] = useState("");
  const selected = useComposerStore((state) => state.entries[conversationId]?.skillIds ?? NO_SKILLS);
  const skills = useQuery({ queryKey: ["skills"], queryFn: ({ signal }) => api.listSkills(signal) });
  const settings = useQuery({ queryKey: ["settings", "agent"], queryFn: ({ signal }) => api.getAgentSettings(signal) });
  const enabled = settings.data?.fields.enabled_skill_ids;
  const filtered = skills.data?.skills.filter((skill) => `${skill.title} ${skill.description} ${skill.id}`.toLocaleLowerCase().includes(search.toLocaleLowerCase())) ?? [];
  return <>
    <button type="button" className="wb-composer-summary wb-composer-icon" ref={anchor} aria-label="操作与技能" title="选择本轮技能" aria-haspopup="dialog" aria-expanded={open} onClick={() => setOpen(true)}>
      <WandSparkles size={16} aria-hidden />{selected.length > 0 && <span className="wb-skill-count">{selected.length}</span>}
    </button>
    <Popover open={open} anchor={anchor} title="本轮技能指南" onClose={() => setOpen(false)} width={400} className="wb-composer-popover">
      <p className="wb-hint">手动多选，仅随本轮消息提交。全局启用不会自动选取；指南只能收窄工具能力，不能批准路径、补造转换目标或证明行为等价。</p>
      <label className="wb-popup-search">搜索技能<input type="search" value={search} onChange={(e) => setSearch(e.target.value)} /></label>
      {(skills.isPending || settings.isPending) && <p role="status">加载技能目录与启用配置…</p>}
      {(skills.isError || settings.isError) && <p role="alert">技能目录或配置加载失败，不能新增选择。<Button onClick={() => { void skills.refetch(); void settings.refetch(); }}>重试</Button></p>}
      <div className="wb-selection-list" role="group" aria-label="可选技能">{filtered.map((skill) => <SelectionItem key={skill.id} title={skill.title}
        description={<>{skill.description}<br />工具：{skill.allowed_tools.join("、") || "无"}<br />阶段：{skill.phases.join("、")} · v{skill.version} · 指南预算 {skill.fragment_budget} 字符{enabled?.includes(skill.id) === false ? " · 全局已禁用" : ""}</>}
        selected={selected.includes(skill.id)} multiple disabled={!selected.includes(skill.id) && (skills.isError || settings.isError || !enabled?.includes(skill.id))}
        onSelect={() => composerController.setSkills(conversationId, selected.includes(skill.id) ? selected.filter((id) => id !== skill.id) : [...selected, skill.id])} />)}</div>
      {skills.data && filtered.length === 0 && <p role="status">没有匹配的技能。</p>}
      {enabled && selected.some((id) => !enabled.includes(id)) && <p role="alert">已选技能包含全局禁用项，选择不会被静默移除。请移除这些技能或在设置中心重新启用；否则后端会拒绝本轮提交。</p>}
      <Button onClick={() => setOpen(false)}>完成选择</Button>
    </Popover>
  </>;
}
