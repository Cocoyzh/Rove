from abc import ABC, abstractmethod
from typing import List, Optional, Callable
import os
import threading
import time
from rove.llm.metering import USAGE_METER
from rove.llm.types import LLMResponse, LLMRequest, Usage
from rove.agent.messages import Message, ToolCall

CONTEXT_WINDOWS = {
    "claude-opus-5": 1_000_000,
    "claude-sonnet-5": 1_000_000,
    "claude-haiku-4-5": 200_000,
}
DEFAULT_CONTEXT_WINDOW = 1_000_000


def parse_context_window_env(var_name: str) -> Optional[int]:
    """解析正整数上下文窗口环境变量；未设置或为空返回 None，非法值抛 ValueError。"""
    raw = os.getenv(var_name)
    if raw is None or not raw.strip():
        return None
    try:
        value = int(raw.strip())
    except ValueError as e:
        raise ValueError(f"{var_name} 必须是正整数，当前值: {raw!r}") from e
    if value <= 0:
        raise ValueError(f"{var_name} 必须是正整数，当前值: {raw!r}")
    return value


def resolve_env_context_window(model_id: str) -> tuple[Optional[int], Optional[str]]:
    """按模型角色匹配环境变量覆盖，避免主模型的 LLM_CONTEXT_WINDOW 误盖 fast 模型。"""
    main_model = os.getenv("LLM_MODEL_ID")
    fast_model = os.getenv("LLM_FAST_MODEL_ID")
    if fast_model and model_id == fast_model and model_id != main_model:
        value = parse_context_window_env("LLM_FAST_CONTEXT_WINDOW")
        return (value, "env:LLM_FAST_CONTEXT_WINDOW") if value is not None else (None, None)
    if main_model and model_id == main_model:
        value = parse_context_window_env("LLM_CONTEXT_WINDOW")
        return (value, "env:LLM_CONTEXT_WINDOW") if value is not None else (None, None)
    return (None, None)

# 思考模型耗尽输出 Token 时的兜底文本前缀（_build_response），
# 供下游（如 L4 摘要）识别"拿到的是思维链碎片而非正式产出"
THINKING_FALLBACK_MARKER = "*(思考中已达Token上限)*"

class BaseLLMAdapter(ABC):
    def __init__(self, model: str, api_key: str, base_url: Optional[str], timeout: Optional[int],
                 context_window: Optional[int] = None,
                 context_window_source: Optional[str] = None):
        self.model = model
        self.api_key = api_key
        self.base_url = base_url
        self.timeout = timeout
        self._client = None
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.call_count = 0
        self.last_input_tokens = 0
        self.last_output_tokens = 0
        self.cjk_token_ratio = 1.3
        if context_window:
            self.context_window = context_window
            self.context_window_source = context_window_source or "override"
        elif self.model in CONTEXT_WINDOWS:
            self.context_window = CONTEXT_WINDOWS[self.model]
            self.context_window_source = "registry"
        else:
            self.context_window = DEFAULT_CONTEXT_WINDOW
            self.context_window_source = "default"

    def _record_usage(self, response: LLMResponse) -> LLMResponse:
        if response.usage:
            # 按配置的模型名记，不用 response.model：服务端可能返回带版本号的名字，平台查不到单价
            USAGE_METER.record(self.model, response.usage, response.latency_ms)
            self.total_input_tokens += response.usage.input_tokens
            self.total_output_tokens += response.usage.output_tokens
            self.call_count += 1
            self.last_input_tokens = response.usage.input_tokens
            self.last_output_tokens = response.usage.output_tokens

            content = response.content or ""
            c_len = len(content)
            # 校准仅取纯文本响应：tool_use 的 JSON 结构开销与思考 token
            # 同样计入 output_tokens，混入会把 observed 比例系统性抬高
            if c_len > 0 and not response.tool_calls and response.usage.output_tokens > 0:
                b_len = len(content.encode("utf-8", errors="ignore"))
                non_ascii = (b_len - c_len) // 2
                if non_ascii >= 20:
                    ascii_chars = c_len - non_ascii
                    remaining = response.usage.output_tokens - (ascii_chars / 3.8)
                    if remaining > 0:
                        observed = max(0.5, min(2.5, remaining / non_ascii))
                        self.cjk_token_ratio = round(self.cjk_token_ratio * 0.5 + observed * 0.5, 3)
        return response

    @abstractmethod
    def _create_client(self):
        """每个provider一个Client"""

    @abstractmethod
    def complete(self, request: LLMRequest) -> LLMResponse:
        """"""

    @abstractmethod
    def stream(self, request: LLMRequest,
               on_text: Optional[Callable[[str], None]] = None) -> LLMResponse:
        """"""

class AnthropicLLMAdapter(BaseLLMAdapter):
    def _create_client(self):
        try:
            from anthropic import Anthropic
        except ImportError:
            raise ImportError("请先安装Anthropic: pip install anthropic")

        return Anthropic(base_url=self.base_url,
                         api_key=self.api_key,
                         timeout=self.timeout)

    @staticmethod
    def _convert_messages(messages: List[Message]) -> List[dict]:
        result: List[dict] = []
        for msg in messages:
            if msg.role == "user":
                last = result[-1] if result else None
                if last is not None and last["role"] == "user":
                    if isinstance(last["content"], str):
                        last["content"] = f"{last['content']}\n\n{msg.content or ''}"
                    elif isinstance(last["content"], list):
                        last["content"].append({"type": "text", "text": msg.content or ""})
                else:
                    result.append({"role": "user", "content": msg.content})
            elif msg.role == "assistant":
                blocks: list = []
                if msg.content:
                    blocks.append({"type": "text", "text": msg.content})
                for tc in msg.tool_calls or []:
                    blocks.append({
                        "type": "tool_use",
                        "id": tc.tool_id,
                        "name": tc.tool_name,
                        "input": tc.tool_args,
                    })
                if not blocks:
                    blocks.append({"type": "text", "text": "(empty)"})
                result.append({"role": "assistant", "content": blocks})
            else:  # role == "tool"
                block = {"type": "tool_result",
                         "tool_use_id": msg.tool_call_id,
                         "content": msg.content}
                last = result[-1] if result else None
                if last is not None and last["role"] == "user":
                    if isinstance(last["content"], list):
                        last["content"].append(block)
                    else:
                        last["content"] = [{"type": "text", "text": last["content"]}, block]
                else:
                    result.append({"role": "user", "content": [block]})
        return result

    @staticmethod
    def _build_response(message, latency_ms: int = 0) -> LLMResponse:
        contents = []
        tool_calls: list[ToolCall] = []

        for block in message.content:
            if block.type == "text":
                contents.append(block.text)
            elif block.type == "tool_use":
                tool_id = block.id
                tool_name = block.name
                tool_args = block.input
                tool_calls.append(ToolCall(tool_id=tool_id,
                                           tool_name=tool_name,
                                           tool_args=tool_args))
        text = "\n".join(contents)
        if not text and not tool_calls:
            # 兼容仅有思考块或耗尽输出 Token 的场景
            for block in message.content:
                if getattr(block, "type", "") == "thinking" and getattr(block, "thinking", ""):
                    text = f"{THINKING_FALLBACK_MARKER}: {block.thinking[:200]}..."
                    break
        usage = None
        if hasattr(message, "usage"):
            cache_read = getattr(message.usage, "cache_read_input_tokens", 0) or 0
            cache_creation = getattr(message.usage, "cache_creation_input_tokens", 0) or 0
            raw_input = getattr(message.usage, "input_tokens", 0) or 0
            total_input = raw_input + cache_read + cache_creation
            usage = Usage(input_tokens=total_input,
                          output_tokens=getattr(message.usage, "output_tokens", 0) or 0,
                          cache_read_tokens=cache_read,
                          cache_write_tokens=cache_creation)
        return LLMResponse(
            content=text,
            tool_calls=tool_calls,
            model=message.model,
            stop_reason=str(message.stop_reason),
            latency_ms=latency_ms,
            usage=usage
        )


    def complete(self, request: LLMRequest) -> LLMResponse:
        if not self._client:
            self._client = self._create_client()

        start_time = time.time()

        response = self._client.messages.create(
            messages=self._convert_messages(request.messages),  # type: ignore[arg-type]
            model=self.model,
            system=request.system_prompt,
            tools=request.tools,
            max_tokens=request.max_tokens
        )

        end_time = time.time()
        latency_ms = int((end_time - start_time) * 1000)

        return self._record_usage(self._build_response(message=response, latency_ms=latency_ms))

    def stream(self, request: LLMRequest,
               on_text: Optional[Callable[[str], None]] = None) -> LLMResponse:
        if not self._client:
            self._client = self._create_client()

        start_time = time.time()
        with self._client.messages.stream(max_tokens=request.max_tokens,
                                          messages=self._convert_messages(request.messages),  # type: ignore[arg-type]
                                          system=request.system_prompt,
                                          tools=request.tools,
                                          model=self.model) as stream:
            if on_text:
                for text in stream.text_stream:
                    on_text(text)
            final = stream.get_final_message()
        end_time = time.time()
        latency_ms = int((end_time - start_time) * 1000)

        return self._record_usage(self._build_response(message=final, latency_ms=latency_ms))


# ==================== 模型路由 ====================

class AdapterFactory:
    """按 model id 缓存适配器实例：同 id 复用同一 adapter（及其懒加载 client），
    供 dispatch_subagent 等旁路任务按需取用不同模型，避免重复建连。"""

    def __init__(self):
        self._adapters: dict[str, BaseLLMAdapter] = {}
        self._lock = threading.Lock()

    def get(self, model_id: str) -> BaseLLMAdapter:
        with self._lock:
            adapter = self._adapters.get(model_id)
            if adapter is None:
                adapter = self.build(model_id)
                self._adapters[model_id] = adapter
            return adapter

    @staticmethod
    def build(model_id: str) -> "AnthropicLLMAdapter":
        context_window, context_window_source = resolve_env_context_window(model_id)
        return AnthropicLLMAdapter(
            model=model_id,
            api_key=os.getenv("LLM_API_KEY", ""),
            base_url=os.getenv("LLM_BASE_URL"),
            timeout=int(os.getenv("LLM_TIMEOUT", "60")),
            context_window=context_window,
            context_window_source=context_window_source,
        )

    @staticmethod
    def resolve(role: str) -> str:
        """角色名 → 具体 model id：main=LLM_MODEL_ID；
        fast=LLM_FAST_MODEL_ID（未配置回落主模型，保证行为与现在一致）。"""
        main = os.getenv("LLM_MODEL_ID", "claude-sonnet-5")
        if role == "fast":
            return os.getenv("LLM_FAST_MODEL_ID") or main
        return role if role and role != "main" else main


ADAPTER_FACTORY = AdapterFactory()


# ==================== 成本核算 ====================

# 每百万 token 单价（USD）：(input, output)，未知模型按 DEFAULT_PRICING 估算。
# 只是给人看的粗略估算，不用于记账：价格可能过时，也不区分缓存。记账用平台的 model_prices 表
MODEL_PRICING = {
    "claude-opus-5": (15.0, 75.0),
    "claude-sonnet-5": (3.0, 15.0),
    "claude-haiku-4-5": (0.8, 4.0),
}
DEFAULT_PRICING = (3.0, 15.0)


def estimate_cost_usd(model_id: str, input_tokens: int, output_tokens: int) -> float:
    in_price, out_price = MODEL_PRICING.get(model_id, DEFAULT_PRICING)
    return round((input_tokens * in_price + output_tokens * out_price) / 1_000_000, 6)