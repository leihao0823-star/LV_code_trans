"""Bounded, ordered logic summaries for verified saved-graph material."""

from __future__ import annotations

from dataclasses import dataclass
import json
from typing import Optional, Tuple


def _unique_fields(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("duplicate summary field")
    return result


@dataclass(frozen=True)
class LogicOverview:
    outputs: Tuple[str, ...]
    frames: Tuple[str, ...]
    mode: str = "general"

    @property
    def instruction(self) -> str:
        if self.mode == "sentence":
            return ("现在回答用户问题。只写一句不超过 120 字的纯文本，按输入来源 → 关键处理 → 输出去向概括。"
                    "材料是执行体节选，未展开的内部行为不能推断。\n")
        frame_names = {"F{}".format(i): name for i, name in enumerate(self.frames, 1)}
        return (
            "现在回答用户问题。只返回一个 JSON 对象，不加代码围栏或说明。"
            '结构为 {"主线":"一句话","处理":["阶段说明"],"写帧":{},"输出":{}}。'
            "主线在 100 字内说明输入来源 → 关键处理 → 输出去向。"
            + "处理写 1 至 {} 个有实质差异的阶段，每项最多 120 字。".format(1 if self.mode == "brief" else 3)
            + "按实际数据依赖组织，不把并行分支说成串行。交代改变结果的条件两侧、循环边界与回写。"
            "写帧对象按下列编号逐个填写，每个值用一句话概括实际来源、关键变换和写入，重复调用说明循环条件："
            + json.dumps(frame_names, ensure_ascii=False)
            + "。输出对象按下列端子名逐项说明最终取值来源，勿重复主线："
            + json.dumps(self.outputs, ensure_ascii=False)
            + "。两个对象的值均为不超过 120 字的单行纯文本，无键时填 {}。"
            "不抄源码、临时变量、文件路径或类型表。只依据下列节选，缺少影响结果的证据时在对应项注明待核实。"
            "未展开的子 VI 不推断内部行为。\n"
        )

    @property
    def retry_instruction(self) -> str:
        if self.mode == "sentence":
            return "上次格式或长度不符，请仅给出一句 120 字内的纯文本。\n"
        return "上次格式或条目不完整，请按指定键重新给出完整 JSON，检查长度与重复项。\n"

    def render(self, text: str) -> Optional[str]:
        if not isinstance(text, str):
            return None
        text = text.strip()
        if self.mode == "sentence":
            if not text or len(text) > 120 or not text.isprintable() or text.startswith(("{", "[", "```")):
                return None
            return text
        if text.startswith("```json") and text.endswith("```"):
            text = text[7:-3].strip()
        try:
            reply = json.loads(text, object_pairs_hook=_unique_fields)
        except (TypeError, ValueError, RecursionError):
            return None
        if not isinstance(reply, dict) or set(reply) != {"主线", "处理", "写帧", "输出"}:
            return None
        steps, frames, outputs = reply["处理"], reply["写帧"], reply["输出"]
        if not isinstance(steps, list) or not 1 <= len(steps) <= (1 if self.mode == "brief" else 3):
            return None
        keys = ["F{}".format(i) for i in range(1, len(self.frames) + 1)]
        if not isinstance(frames, dict) or set(frames) != set(keys):
            return None
        if not isinstance(outputs, dict) or set(outputs) != set(self.outputs):
            return None
        fields = [reply["主线"]] + steps + list(frames.values()) + list(outputs.values())
        if any(not isinstance(s, str) or not s.strip() or len(s) > 120 or not s.isprintable() for s in fields):
            return None
        if len(reply["主线"]) > 100 or len({s.strip() for s in steps}) != len(steps):
            return None
        sections = [reply["主线"].strip(), "\n".join("{}. {}".format(i, step.strip())
                                                    for i, step in enumerate(steps, 1))]
        if frames:
            sections.append("**写帧逻辑**\n\n" + "\n".join(
                "- {}  {}".format(name, frames[key].strip()) for key, name in zip(keys, self.frames)))
        if outputs:
            sections.append("**输出**\n\n" + "\n".join(
                "- {}  {}".format(name, outputs[name].strip()) for name in self.outputs))
        return "\n\n".join(sections)
