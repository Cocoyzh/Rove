"""Step 1 观测基线与上下文窗口解析测试：全部离线，不改动外部 JSONL 事件协议。"""

import io
import json
from types import SimpleNamespace

import pytest
from rich.console import Console

from rove.agent.lead_agent import LeadAgent
from rove.agent.messages import Message, ToolCall
from rove.agent.observers import JsonlObserver
from rove.cli.headless import EXIT_CODES, _build_agent, execute
from rove.cli.main import show_context, show_status
from rove.context.compaction import (
    CompactionEvent,
    compact_history,
    estimate_messages_tokens,
    reactive_compact,
    run_pipeline,
)
from rove.context.inspector import estimate_request_breakdown, short_hash
from rove.llm.adapters import (
    AdapterFactory,
    AnthropicLLMAdapter,
    DEFAULT_CONTEXT_WINDOW,
    parse_context_window_env,
    resolve_env_context_window,
)
from rove.llm.metering import ModelTotals, UsageMeter, cache_hit_ratio, summarize_usage
from rove.llm.types import LLMRequest, LLMResponse, Usage
from rove.security.permissions import PermissionPolicy
from rove.tools.registry import Tool, ToolRegistry
from test_observers import ScriptedLLM


# ---------- 上下文窗口解析与来源 ----------

def test_parse_context_window_env(monkeypatch):
    monkeypatch.delenv("LLM_CONTEXT_WINDOW", raising=False)
    assert parse_context_window_env("LLM_CONTEXT_WINDOW") is None

    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "   ")
    assert parse_context_window_env("LLM_CONTEXT_WINDOW") is None

    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "128000")
    assert parse_context_window_env("LLM_CONTEXT_WINDOW") == 128000

    for bad in ("0", "-100", "abc"):
        monkeypatch.setenv("LLM_CONTEXT_WINDOW", bad)
        with pytest.raises(ValueError):
            parse_context_window_env("LLM_CONTEXT_WINDOW")


def test_resolve_env_context_window_isolates_fast_model(monkeypatch):
    monkeypatch.setenv("LLM_MODEL_ID", "deepseek-chat")
    monkeypatch.setenv("LLM_FAST_MODEL_ID", "claude-haiku-4-5")
    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "128000")
    monkeypatch.delenv("LLM_FAST_CONTEXT_WINDOW", raising=False)

    assert resolve_env_context_window("deepseek-chat") == (128000, "env:LLM_CONTEXT_WINDOW")
    # fast 模型不得误继承主模型的 LLM_CONTEXT_WINDOW
    assert resolve_env_context_window("claude-haiku-4-5") == (None, None)

    main_adapter = AdapterFactory.build("deepseek-chat")
    fast_adapter = AdapterFactory.build("claude-haiku-4-5")
    unknown_adapter = AdapterFactory.build("other-model")

    assert (main_adapter.context_window, main_adapter.context_window_source) == (
        128000, "env:LLM_CONTEXT_WINDOW"
    )
    assert (fast_adapter.context_window, fast_adapter.context_window_source) == (
        200_000, "registry"
    )
    assert (unknown_adapter.context_window, unknown_adapter.context_window_source) == (
        DEFAULT_CONTEXT_WINDOW, "default"
    )

    monkeypatch.setenv("LLM_FAST_CONTEXT_WINDOW", "64000")
    fast_override = AdapterFactory.build("claude-haiku-4-5")
    assert (fast_override.context_window, fast_override.context_window_source) == (
        64000, "env:LLM_FAST_CONTEXT_WINDOW"
    )


def test_headless_invalid_context_window_returns_config_error(monkeypatch):
    import argparse

    monkeypatch.setenv("LLM_MODEL_ID", "m")
    monkeypatch.setenv("LLM_API_KEY", "k")
    monkeypatch.setenv("LLM_CONTEXT_WINDOW", "not-a-number")
    buf = io.StringIO()
    obs = JsonlObserver(buf)
    args = argparse.Namespace(approval_mode="strict", max_steps=5)
    assert execute(lambda state: _build_agent(args, obs), "go", obs) == EXIT_CODES["config_error"]
    last = json.loads(buf.getvalue().splitlines()[-1])
    assert last["reason"] == "config_error"
    assert "LLM_CONTEXT_WINDOW" in last["detail"]


# ---------- 用量快照与缓存命中率 ----------

def test_usage_meter_snapshot_and_weighted_cache_hit_ratio():
    meter = UsageMeter()
    assert summarize_usage(meter.snapshot())["cache_hit_ratio"] is None

    # model A: 100 input (80 cache read), model B: 300 input (0 cache read)
    # token 加权命中率必须是 80/400 = 0.2，而不是简单平均 (0.8 + 0.0)/2 = 0.4
    meter.record("model-a", Usage(input_tokens=100, output_tokens=10, cache_read_tokens=80, cache_write_tokens=10), 12)
    meter.record("model-b", Usage(input_tokens=300, output_tokens=20, cache_read_tokens=0, cache_write_tokens=0), 34)

    snap = meter.snapshot()
    # snapshot 返回副本：外部改动不影响 meter 内部状态
    snap["model-a"].cache_read_tokens = 999999
    fresh = meter.snapshot()
    assert fresh["model-a"].cache_read_tokens == 80
    assert cache_hit_ratio(ModelTotals()) is None

    summary = summarize_usage(fresh)
    assert summary["calls"] == 2
    assert summary["input_tokens"] == 310
    assert summary["cache_read_tokens"] == 80
    assert summary["cache_write_tokens"] == 10
    assert summary["output_tokens"] == 30
    assert summary["total_input_tokens"] == 400
    assert summary["cache_hit_ratio"] == pytest.approx(0.2)
    assert summary["by_model"]["model-a"]["cache_hit_ratio"] == pytest.approx(0.8)
    assert summary["by_model"]["model-b"]["cache_hit_ratio"] == pytest.approx(0.0)


# ---------- 请求上下文分段估算 ----------

def test_estimate_request_breakdown_non_overlapping():
    base_sys = "System instructions " * 10
    memory_block = "<working-memory>\nGoal: learn context engineering\n</working-memory>"
    tools = [{"name": "read_file", "description": "read a file", "input_schema": {"type": "object"}}]
    messages = [
        Message(role="user", content="hello world"),
        Message(role="assistant", content="reading", tool_calls=[ToolCall("c1", "read_file", {"path": "a.py"})]),
        Message(role="tool", tool_call_id="c1", content="print('hi')" * 20),
    ]

    bd = estimate_request_breakdown(base_sys, tools, messages, memory_block=memory_block)
    assert bd.system_tokens > 0
    assert bd.memory_tokens > 0
    assert bd.tools_tokens > 0
    assert bd.user_tokens > 0
    assert bd.assistant_tokens > 0
    assert bd.tool_result_tokens > 0
    assert bd.message_count == 3
    assert bd.messages_tokens == bd.user_tokens + bd.assistant_tokens + bd.tool_result_tokens
    assert bd.total_estimated_tokens == bd.system_tokens + bd.memory_tokens + bd.tools_tokens + bd.messages_tokens

    # memory 不重复计入 system：去掉 memory 后只有 memory_tokens 归零，system_tokens 不变
    bd_no_mem = estimate_request_breakdown(base_sys, tools, messages, memory_block="")
    assert bd_no_mem.system_tokens == bd.system_tokens
    assert bd_no_mem.memory_tokens == 0
    assert bd.total_estimated_tokens - bd_no_mem.total_estimated_tokens == bd.memory_tokens

    assert short_hash("a") == short_hash("a")
    assert short_hash("a") != short_hash("b")


# ---------- 压缩观测回调 ----------

class _SummaryLLM(AnthropicLLMAdapter):
    def __init__(self, context_window=50_000):
        super().__init__(model="test-m", api_key="k", base_url=None, timeout=1, context_window=context_window)

    def complete(self, request: LLMRequest) -> LLMResponse:
        return LLMResponse(content="紧凑摘要", tool_calls=[], model="test-m", stop_reason="end_turn", usage=Usage(50, 10))


def test_compaction_emits_events_without_changing_return_contract():
    events: list[CompactionEvent] = []
    messages = [Message(role="user", content="目标")] + [
        Message(role="assistant", content=f"step {i}: " + "y" * 3000) for i in range(40)
    ]
    result = run_pipeline(_SummaryLLM(context_window=50_000), messages, on_event=events.append)
    assert isinstance(result, list)
    assert any(ev.layer == "L4" for ev in events)
    l4 = next(ev for ev in events if ev.layer == "L4")
    assert l4.before_tokens > l4.after_tokens
    assert l4.before_messages > l4.after_messages

    manual_events: list[CompactionEvent] = []
    compact_history(_SummaryLLM(), messages, on_event=manual_events.append)
    assert [ev.layer for ev in manual_events] == ["L4"]

    reactive_events: list[CompactionEvent] = []
    reactive_compact(_SummaryLLM(), messages, on_event=reactive_events.append)
    assert [ev.layer for ev in reactive_events] == ["reactive"]


def test_compaction_event_tokens_share_one_scope():
    """before / after 都只算消息本身：API 实测值还含 system 和工具定义，混用会把压缩效果报大。"""
    messages = [Message(role="user", content="目标")] + [
        Message(role="assistant", content=f"step {i}: " + "y" * 3000) for i in range(40)
    ]
    expected = estimate_messages_tokens(messages)
    llm = _SummaryLLM(context_window=50_000)
    llm.last_input_tokens = expected + 30_000   # 模拟 system + 工具定义占 30K

    for run in (run_pipeline, compact_history, reactive_compact):
        events: list[CompactionEvent] = []
        run(llm, list(messages), on_event=events.append)
        assert [ev.before_tokens for ev in events] == [expected]


# ---------- LeadAgent 诊断字段 & CLI 展示（不改变 JsonlObserver 事件） ----------

def test_lead_agent_records_diagnostics_without_altering_jsonl_events(tmp_path, monkeypatch):
    from rove.tools.background import BackGroundManager
    from rove.team.message_bus import MessageBus

    monkeypatch.setattr("rove.agent.lead_agent.BUS", MessageBus(tmp_path / "inbox"))
    monkeypatch.setattr("rove.agent.lead_agent.bg_manager", BackGroundManager())

    registry = ToolRegistry(PermissionPolicy(tmp_path), lambda *a, **k: True)
    registry.register(Tool("echo", "echo", {"type": "object", "properties": {}}, handler=lambda **kw: "ok"))
    llm = ScriptedLLM([
        LLMResponse(
            content="step0",
            tool_calls=[ToolCall("c1", "echo", {})],
            model="mock",
            stop_reason="tool_use",
            usage=Usage(input_tokens=200, output_tokens=20, cache_read_tokens=100, cache_write_tokens=20),
        ),
        LLMResponse(
            content="done",
            tool_calls=[],
            model="mock",
            stop_reason="end_turn",
            usage=Usage(input_tokens=250, output_tokens=15, cache_read_tokens=200, cache_write_tokens=0),
        ),
    ])
    buf = io.StringIO()
    agent = LeadAgent(llm, registry, max_steps=5, observer=JsonlObserver(buf))
    agent.run("check diagnostics")

    # 外部 JSONL 事件序列保持完全不变
    types = [json.loads(line)["type"] for line in buf.getvalue().splitlines()]
    assert types == ["assistant_text", "tool_call", "tool_result", "assistant_text", "usage"]

    assert agent.last_breakdown is not None
    assert agent.last_breakdown.total_estimated_tokens > 0
    assert agent.last_request_meta is not None
    assert agent.last_request_meta["actual_input_tokens"] == 250
    assert agent.last_request_meta["cache_read_tokens"] == 200
    assert agent.last_request_meta["uncached_input_tokens"] == 50
    assert agent.last_request_meta["cache_hit_ratio"] == pytest.approx(0.8)

    # /context 与 /status 能完整渲染新增诊断信息
    ctx_console = Console(file=io.StringIO(), force_terminal=False, width=160)
    status_console = Console(file=io.StringIO(), force_terminal=False, width=160)
    monkeypatch.setattr("rove.cli.main.console", ctx_console)
    show_context(agent, llm)
    ctx_out = ctx_console.file.getvalue()
    assert "source:" in ctx_out
    assert "压缩水位" in ctx_out
    assert "前缀哈希" in ctx_out
    assert "上次请求估算构成" in ctx_out
    assert "hit=80.0%" in ctx_out

    monkeypatch.setattr("rove.cli.main.console", status_console)
    show_status(agent, llm)
    status_out = status_console.file.getvalue()
    assert "source:" in status_out
    assert "压缩次数" in status_out

    # reset 清空会话级诊断记录
    agent.reset()
    assert agent.last_breakdown is None
    assert agent.last_request_meta is None
    assert agent.compaction_events == []
