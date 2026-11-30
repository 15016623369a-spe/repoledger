"""上下文装配 + token 计量 + 预算。

核心约束：请求 = 日志的纯函数。
  assemble(session, budget) 只看 events + config，不做任何隐藏状态累加。
所以两次跑同一个 case，只要日志一致，请求就逐字节一致 —— 可直接 diff。
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Any

from .events import EventType
from .session import Session, derive_messages

# ---------------------------------------------------------------- token 计量
# 不引入 tiktoken：它是"准"，但会带来平台依赖和模型版本耦合。
# 这里用可解释的近似口径：CJK 1 字≈1 token，其它 4 字符≈1 token。
# 口径写死在这里，评测时"计费/压力/近似构成"三者可分开算。

def estimate_tokens(text: str | None) -> int:
    if not text:
        return 0
    cjk = 0
    for ch in text:
        o = ord(ch)
        if 0x4E00 <= o <= 0x9FFF or 0x3040 <= o <= 0x30FF or 0xAC00 <= o <= 0xD7AF:
            cjk += 1
    other = len(text) - cjk
    return cjk + other // 4 + 1


def estimate_messages_tokens(messages: list[dict[str, Any]]) -> int:
    total = 0
    for m in messages:
        total += 4  # role/分隔符的固定开销
        total += estimate_tokens(m.get("content"))
        for call in m.get("tool_calls") or []:
            total += estimate_tokens(str(call.get("function", {}).get("arguments", "")))
            total += 8
    return total


# ---------------------------------------------------------------- 预算
@dataclass
class Budget:
    """一次 run 的硬预算。全部可从日志派生，不依赖内存计数。"""

    max_turns: int = 40              # 模型调用次数上限
    max_tool_calls: int = 120        # 工具调用总数上限
    max_input_tokens: int = 60_000   # 单次请求输入预算
    max_total_tokens: int = 800_000  # 全程 token 预算
    deadline_s: float = 3600.0       # 墙钟时间上限

    @classmethod
    def from_config(cls, cfg: dict[str, Any]) -> "Budget":
        b = cls()
        for k in b.__dict__:
            if k in (cfg.get("budget") or {}):
                setattr(b, k, type(getattr(b, k))((cfg["budget"] or {})[k]))
        return b

    def as_dict(self) -> dict[str, Any]:
        return self.__dict__.copy()


def deadline_exceeded(session: Session, budget: Budget) -> bool:
    st = session.start_event()
    if not st:
        return False
    import datetime as _dt
    started = _dt.datetime.fromisoformat(st.ts)
    elapsed = (_dt.datetime.now(_dt.timezone.utc) - started).total_seconds()
    return elapsed > budget.deadline_s


# ---------------------------------------------------------------- 装配
#
# 折叠必须给出**真的**指针。
#
# 旧实现把折叠结果替换成一句固定文案"原始内容见日志 artifacts"——没有路径，
# 而且小于预览上限的工具结果根本没有 artifact。模型读到这句话既不知道去哪里找，
# 也没有能力去找：它读不到 events.jsonl。于是"折叠为证据指针"只是一句话。
#
# 现在每条工具结果在写入日志时都会落一份 artifact（见 tools.py 的 _prune_maybe），
# 折叠时把路径拼进指针，模型可以直接用 read_artifact 取回原文。
COLLAPSE_MARK = "[collapsed: 原始结果没有落盘（合成结果或子 agent 摘要），无法取回]"


def _pointer(artifact: str | None) -> str:
    """折叠后的占位文案。有 artifact 才是指针，没有就如实说取不回。"""
    if not artifact:
        return COLLAPSE_MARK
    return (f"[collapsed: 完整原文在 {artifact}（未截断）；"
            "用 read_artifact 读取，或传 pattern 按正则搜索]")

# 工具结果回灌默认上限（第一档：剪枝但保留指针）
DEFAULT_TOOL_PREVIEW = 4000


@dataclass
class Assembled:
    messages: list[dict[str, Any]]
    est_tokens: int
    collapsed: int = 0          # 被折叠的工具消息数
    included_events: int = 0
    over_budget: bool = False   # 折无可折仍然超预算 → 此时才值得动用摘要

    def header(self, *, provider: str, model: str, tool_names: list[str]) -> dict[str, Any]:
        """这次请求到底带了什么 —— 记进日志，方便事后逐字节解释差异。"""
        return {
            "provider": provider,
            "model": model,
            "tools": tool_names,
            "message_count": len(self.messages),
            "est_tokens_in": self.est_tokens,
            "collapsed_tool_messages": self.collapsed,
            "included_events": self.included_events,
            "over_budget": self.over_budget,
        }


def _artifact_index(events: list) -> dict[str, str]:
    """call_id → artifact 相对路径。折叠时用它把占位文案换成真指针。"""
    index: dict[str, str] = {}
    for event in events:
        if event.type != EventType.TOOL_RESULT:
            continue
        artifact = event.data.get("artifact")
        call_id = event.data.get("call_id")
        if artifact and call_id:
            index[str(call_id)] = str(artifact)
    return index


def assemble(session: Session, budget: Budget) -> Assembled:
    """纯函数：日志 + 预算 → 请求消息。

    压力处理是**确定性的**：从最旧的 tool 消息开始折叠成指针，
    直到估算 token 落到预算的 80% 以下。不做模型调用，不产生事件。
    """
    events = session.events
    messages = derive_messages(events)
    artifacts = _artifact_index(events)
    est = estimate_messages_tokens(messages)
    ceiling = int(budget.max_input_tokens * 0.8)
    collapsed = 0

    if est > ceiling:
        # 从旧到新折叠 tool 消息，一直折到进入预算为止；
        # 只保留最近 2 条不动（它们通常和当前决策直接相关）。
        tool_indices = [i for i, m in enumerate(messages) if m.get("role") == "tool"]
        reserved = 2
        for idx in tool_indices[:-reserved] if len(tool_indices) > reserved else []:
            if est <= ceiling:
                break
            old = messages[idx]
            before = estimate_tokens(old.get("content"))
            pointer = _pointer(artifacts.get(str(old.get("tool_call_id", ""))))
            messages[idx] = {
                "role": "tool",
                "tool_call_id": old.get("tool_call_id", ""),
                "content": pointer,
            }
            est -= before - estimate_tokens(pointer)
            collapsed += 1

    return Assembled(messages=messages, est_tokens=est, collapsed=collapsed,
                     included_events=len(events), over_budget=est > ceiling)
