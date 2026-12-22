from dataclasses import dataclass
from typing import List, Optional
from rove.agent.messages import Message, ToolCall

@dataclass(frozen=True)
class Usage:
    input_tokens: int             # 全部输入，含缓存读写：上下文有多长看它
    output_tokens: int
    cache_read_tokens: int = 0    # input_tokens 里命中缓存的部分
    cache_write_tokens: int = 0   # input_tokens 里写入缓存的部分

    @property
    def uncached_input_tokens(self) -> int:
        return self.input_tokens - self.cache_read_tokens - self.cache_write_tokens

    @property
    def total(self) -> int:
        return self.input_tokens + self.output_tokens

@dataclass
class LLMRequest:
    messages: List[Message]
    tools: list
    max_tokens: int
    system_prompt: Optional[str] = None

@dataclass
class LLMResponse:
    content: str
    tool_calls: list[ToolCall]
    model: str
    stop_reason: str
    latency_ms: int = 0
    usage: Optional[Usage] = None