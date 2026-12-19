"""LLM 用量计量：整个进程一份，按模型累计。

为什么不用 adapter 上的 total_*：主循环、子代理、压缩可能各拿一个 adapter，却是同一个模型。
接收方对"同一个模型的累计值"取最大值，两个 adapter 各报各的，小的那份就被吞掉了。
所以累计器只有一份，所有 LLM 调用都经过 BaseLLMAdapter._record_usage 记进来，新增调用点也不会漏。

只报事实（模型、token、耗时），不算钱：单价由平台维护。
"""
import threading
from dataclasses import asdict, dataclass
from typing import Any, Callable, Dict, Optional

from rove.llm.types import Usage


@dataclass
class ModelTotals:
    """某个模型到目前为止的累计值。四类 token 互不重叠，相加就是总量。"""
    calls: int = 0
    input_tokens: int = 0         # 没命中缓存、也没写缓存的输入
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0
    output_tokens: int = 0


class UsageMeter:
    def __init__(self) -> None:
        self._lock = threading.Lock()   # 后台子代理在别的线程里调用 LLM
        self._totals: Dict[str, ModelTotals] = {}
        self._listener: Optional[Callable[..., None]] = None

    def start(self, listener: Optional[Callable[..., None]]) -> None:
        """开始一次 run：清零，并指定每次调用后通知谁。"""
        with self._lock:
            self._totals = {}
            self._listener = listener

    def record(self, model: str, usage: Usage, latency_ms: int) -> None:
        with self._lock:
            t = self._totals.setdefault(model, ModelTotals())
            t.calls += 1
            t.input_tokens += usage.uncached_input_tokens
            t.cache_read_tokens += usage.cache_read_tokens
            t.cache_write_tokens += usage.cache_write_tokens
            t.output_tokens += usage.output_tokens
            # 在锁里通知：事件在 stdout 里的顺序就是累计的顺序
            if self._listener is not None:
                total: Dict[str, Any] = asdict(t)
                self._listener(model=model, latency_ms=latency_ms, total=total)


USAGE_METER = UsageMeter()
