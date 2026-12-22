"""用量计量（S5-D5）：所有调用点都计入、按模型累计、四类 token 不重叠、多线程不丢。"""
import io
import json
import threading
from types import SimpleNamespace

import pytest

from rove.agent.messages import Message
from rove.agent.observers import JsonlObserver
from rove.context.compaction import _summarize_history
from rove.llm.adapters import AnthropicLLMAdapter
from rove.llm.metering import USAGE_METER, UsageMeter
from rove.llm.types import LLMRequest, Usage


def _adapter(model="m", read=70, write=20):
    """真 adapter + 假 SDK client：走真实的 complete → _build_response → _record_usage。"""
    message = SimpleNamespace(
        content=[SimpleNamespace(type="text", text="摘要")], model=f"{model}-20261214", stop_reason="end_turn",
        usage=SimpleNamespace(input_tokens=10, cache_read_input_tokens=read,
                              cache_creation_input_tokens=write, output_tokens=5))
    a = AnthropicLLMAdapter(model=model, api_key="k", base_url=None, timeout=1)
    a._client = SimpleNamespace(messages=SimpleNamespace(create=lambda **kw: message))
    return a


@pytest.fixture
def events():
    buf = io.StringIO()
    USAGE_METER.start(JsonlObserver(buf).on_llm_call)
    yield lambda: [json.loads(line) for line in buf.getvalue().splitlines()]
    USAGE_METER.start(None)


REQUEST = LLMRequest(messages=[Message(role="user", content="hi")], tools=[], max_tokens=10)


def test_four_token_kinds_do_not_overlap_and_context_size_is_unchanged(events):
    response = _adapter().complete(REQUEST)
    assert response.usage.input_tokens == 100          # 压缩逻辑靠它判断上下文多长，含义不能变
    (e,) = events()
    assert e["type"] == "llm_call" and e["model"] == "m"   # 配置的名字，不是服务端返回的 m-20261214
    assert e["total"] == {"calls": 1, "input_tokens": 10, "cache_read_tokens": 70,
                          "cache_write_tokens": 20, "output_tokens": 5}


def test_two_adapters_of_same_model_share_one_total(events):
    """主循环和子代理各有一个 adapter、同一个模型：累计值必须接着涨，不能各报各的。"""
    _adapter("m").complete(REQUEST)
    _adapter("m").complete(REQUEST)
    _adapter("cheap").complete(REQUEST)
    assert [(e["model"], e["total"]["calls"]) for e in events()] == [("m", 1), ("m", 2), ("cheap", 1)]


def test_compaction_call_is_counted(events):
    _summarize_history(_adapter(), [Message(role="user", content="很长的历史")])
    assert [e["total"]["calls"] for e in events()] == [1]


def test_second_thread_waits_until_first_is_recorded_and_reported():
    """让第一个线程停在"通知"这一步，第二个线程必须等在锁外。

    不用"多开线程猛加，再看总数"：实测去掉锁之后那种写法照样通过，测不出锁在不在。
    """
    meter, reported = UsageMeter(), []
    first_inside, release = threading.Event(), threading.Event()

    def listener(model, latency_ms, total):
        reported.append(total["calls"])
        if len(reported) == 1:
            first_inside.set()
            release.wait(5)

    meter.start(listener)
    a, b = (threading.Thread(target=meter.record, args=("m", Usage(1, 1), 0)) for _ in range(2))
    a.start()
    assert first_inside.wait(5)
    b.start()
    b.join(0.2)
    blocked = b.is_alive()
    release.set()
    a.join(5)
    b.join(5)
    assert blocked, "第一个线程还没记完，第二个就进来了"
    assert reported == [1, 2]
