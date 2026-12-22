"""请求上下文只读诊断：按互不重叠的桶估算输入构成，并计算前缀片段哈希。

仅用于本地观测与评测（CLI /context、测试、对比实验），不改变发送给模型的请求，
也不修改外部 headless JSONL 事件协议。
"""

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any

from rove.agent.messages import Message
from rove.context.compaction import fast_estimate_text_tokens


def short_hash(text: str) -> str:
    """返回文本的 8 位 SHA-256 摘要，便于观察 system/memory/tools 是否每步变化。"""
    return hashlib.sha256(text.encode("utf-8")).hexdigest()[:8]


@dataclass(frozen=True)
class RequestBreakdown:
    """单次 LLM 请求输入 token 的本地估算分段（各桶互不重叠）。"""
    system_tokens: int
    memory_tokens: int
    tools_tokens: int
    user_tokens: int
    assistant_tokens: int
    tool_result_tokens: int
    message_count: int

    @property
    def messages_tokens(self) -> int:
        return self.user_tokens + self.assistant_tokens + self.tool_result_tokens

    @property
    def total_estimated_tokens(self) -> int:
        return self.system_tokens + self.memory_tokens + self.tools_tokens + self.messages_tokens

    def to_dict(self) -> dict[str, Any]:
        return {
            **asdict(self),
            "messages_tokens": self.messages_tokens,
            "total_estimated_tokens": self.total_estimated_tokens,
        }


def estimate_request_breakdown(
    system_prompt: str,
    tools: list[dict[str, Any]],
    messages: list[Message],
    *,
    memory_block: str = "",
    cjk_ratio: float = 1.3,
) -> RequestBreakdown:
    """估算一次请求中各部分的 token 占比。

    调用方应把不含记忆块的核心指令传给 `system_prompt`、把记忆块传给 `memory_block`，
    避免同一段记忆在 system 和 memory 两个桶里重复计数。
    """
    system_tokens = fast_estimate_text_tokens(system_prompt or "", cjk_ratio=cjk_ratio)
    memory_tokens = fast_estimate_text_tokens(memory_block or "", cjk_ratio=cjk_ratio)
    tools_json = json.dumps(tools or [], ensure_ascii=False, sort_keys=True)
    tools_tokens = fast_estimate_text_tokens(tools_json, cjk_ratio=cjk_ratio) if tools else 0

    user_tokens = 0
    assistant_tokens = 0
    tool_result_tokens = 0

    for msg in messages:
        size = 4 + fast_estimate_text_tokens(msg.content or "", cjk_ratio=cjk_ratio)
        if msg.tool_calls:
            for tc in msg.tool_calls:
                args_str = json.dumps(tc.tool_args, ensure_ascii=False)
                size += len(tc.tool_name) + int(len(args_str) / 3.5) + 10
        if msg.role == "user":
            user_tokens += size
        elif msg.role == "assistant":
            assistant_tokens += size
        else:
            tool_result_tokens += size

    return RequestBreakdown(
        system_tokens=system_tokens,
        memory_tokens=memory_tokens,
        tools_tokens=tools_tokens,
        user_tokens=user_tokens,
        assistant_tokens=assistant_tokens,
        tool_result_tokens=tool_result_tokens,
        message_count=len(messages),
    )
