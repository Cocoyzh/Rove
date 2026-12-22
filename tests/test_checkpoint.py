"""步骤级检查点：写入（原子、事件、清理）、补齐中断的工具调用、从检查点恢复。"""
import hashlib
import io
import json
import socket

import pytest

from rove.agent.checkpoint import (FOLLOW_UP_AFTER_INTERRUPT, FOLLOW_UP_RESET, INTERRUPTED_RESULT,
                                  NOT_EXECUTED_RESULT, RESUME_NOTICE, RESUME_NOTICE_RESET,
                             CheckpointWriter, ResumeError, load_resume, repair_pending_tool_calls)
from rove.cli.headless import EXIT_CODES, execute
from rove.agent.lead_agent import LeadAgent
from rove.llm.types import LLMResponse
from rove.agent.messages import Message, ToolCall
from rove.agent.observers import JsonlObserver
from rove.security.permissions import PermissionPolicy
from rove.tools.registry import Tool, ToolRegistry
from test_headless import _assert_pure_jsonl, _events, _rove_run, isolated_bus  # noqa: F401
from test_observers import ScriptedLLM


class RecordingLLM(ScriptedLLM):
    """记下每次请求时的消息历史（深拷贝成 dict，之后 messages 再变也不影响）。"""

    def __init__(self, responses):
        super().__init__(responses)
        self.requests: list[list[dict]] = []

    def complete(self, request):
        self.requests.append([m.to_dict() for m in request.messages])
        return super().complete(request)


class Crash(BaseException):
    """模拟 kill -9：BaseException 穿过 registry 的 except Exception，循环里什么收尾都来不及做。"""


def _tool_use(*calls):
    return LLMResponse(content="", tool_calls=[ToolCall(cid, "work", {"n": cid}) for cid in calls],
                       model="m", stop_reason="tool_use")


def _end(text="done"):
    return LLMResponse(content=text, tool_calls=[], model="m", stop_reason="end_turn")


def _registry(tmp_path, handler):
    registry = ToolRegistry(PermissionPolicy(tmp_path), lambda *a, **k: True)
    registry.register(Tool("work", "do work", {"type": "object", "properties": {}}, handler=handler))
    return registry


def _writer(tmp_path, events, start_seq=0):
    return CheckpointWriter(tmp_path / ".rove" / "checkpoints", tmp_path,
                            lambda **info: events.append(info), start_seq=start_seq)


def _resume_file(tmp_path, ckpt_path, workspace_reset=False, follow_up=None):
    path = tmp_path / ".rove" / "resume.json"
    doc = {"checkpoint": json.loads(ckpt_path.read_text()), "from_attempt": 1, "workspace_reset": workspace_reset}
    if follow_up is not None:
        doc["follow_up"] = follow_up
    path.write_text(json.dumps(doc))
    return path


# ---------- 写 ----------

def test_writer_emits_event_matching_file(tmp_path):
    events = []
    _writer(tmp_path, events)(3, [Message("user", "hi")])

    (info,) = events
    path = tmp_path / info["file"]                      # file 是相对工作区的路径
    assert info["file"] == ".rove/checkpoints/ckpt-000001.json"
    data = path.read_bytes()
    assert info["sha256"] == hashlib.sha256(data).hexdigest() and info["bytes"] == len(data)
    doc = json.loads(data)
    assert (doc["format"], doc["seq"], doc["step"]) == (1, 1, 3)
    assert doc["messages"] == [{"role": "user", "content": "hi"}]
    assert not list(path.parent.glob("*.tmp"))          # 临时文件已经 rename 掉


def test_writer_keeps_last_three_and_continues_seq(tmp_path):
    events = []
    writer = _writer(tmp_path, events, start_seq=10)    # 恢复时接着上一个 attempt 的序号
    for step in range(5):
        writer(step, [Message("user", "hi")])
    names = sorted(p.name for p in (tmp_path / ".rove" / "checkpoints").iterdir())
    assert names == ["ckpt-000013.json", "ckpt-000014.json", "ckpt-000015.json"]
    assert [e["seq"] for e in events] == [11, 12, 13, 14, 15]


def test_writer_failure_does_not_fail_the_run(tmp_path):
    (tmp_path / ".rove").mkdir()
    (tmp_path / ".rove" / "checkpoints").write_text("不是目录")
    events = []
    _writer(tmp_path, events)(0, [Message("user", "hi")])   # 不抛异常
    assert events == []                                       # 没写成就不发事件


def test_agent_checkpoints_after_every_tool_result(tmp_path, isolated_bus):
    events = []
    llm = ScriptedLLM([_tool_use("a", "b"), _tool_use("c"), _end()])
    agent = LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5,
                      checkpoint=_writer(tmp_path, events))
    assert agent.run("go").ok
    # 最后一份是一轮结束时写的（第 2 步，模型不再调工具）
    assert [(e["seq"], e["step"]) for e in events] == [(1, 0), (2, 0), (3, 1), (4, 2)]
    third = json.loads((tmp_path / events[2]["file"]).read_text())
    assert third["messages"][-1] == {"role": "tool", "tool_call_id": "c", "content": "ok"}
    last = json.loads((tmp_path / events[-1]["file"]).read_text())
    assert last["messages"][-1] == {"role": "assistant", "content": "done", "tool_calls": []}


# ---------- 补齐中断的工具调用 ----------

def test_repair_marks_first_missing_interrupted_and_rest_not_executed():
    messages = [
        Message("user", "go"),
        Message("assistant", "", tool_calls=[ToolCall("a", "work", {}), ToolCall("b", "work", {}),
                                             ToolCall("c", "work", {})]),
        Message("tool", "ok", tool_call_id="a"),
    ]
    assert repair_pending_tool_calls(messages) == ["b", "c"]
    assert [(m.tool_call_id, m.content) for m in messages[2:]] == [
        ("a", "ok"), ("b", INTERRUPTED_RESULT), ("c", NOT_EXECUTED_RESULT)]


def test_repair_leaves_complete_history_untouched():
    messages = [
        Message("user", "go"),
        Message("assistant", "", tool_calls=[ToolCall("a", "work", {})]),
        Message("tool", "ok", tool_call_id="a"),
        Message("user", "<reminder>…</reminder>"),
    ]
    before = [m.to_dict() for m in messages]
    assert repair_pending_tool_calls(messages) == []
    assert [m.to_dict() for m in messages] == before


# ---------- 恢复 ----------

def test_resume_after_crash_continues_without_rerunning_finished_tools(tmp_path, isolated_bus):
    """attempt 1：第 1 步的第二个工具执行时进程被杀；attempt 2 从最后一个检查点恢复。"""
    calls = []

    def crash_on_b(**kw):
        calls.append(kw["n"])
        if kw["n"] == "b":
            raise Crash()
        return f"result-{kw['n']}"

    events = []
    first = LeadAgent(ScriptedLLM([_tool_use("x"), _tool_use("a", "b", "c")]),
                      _registry(tmp_path, crash_on_b), max_steps=10, checkpoint=_writer(tmp_path, events))
    with pytest.raises(Crash):
        first.run("fix the bug")
    assert calls == ["x", "a", "b"]
    assert [(e["seq"], e["step"]) for e in events] == [(1, 0), (2, 1)]   # b 没有结果，不会有检查点

    # attempt 2
    state = load_resume(_resume_file(tmp_path, tmp_path / events[-1]["file"]))
    llm = RecordingLLM([_end("all good")])
    second = LeadAgent(llm, _registry(tmp_path, crash_on_b), max_steps=10,
                       checkpoint=_writer(tmp_path, events, start_seq=state.seq))
    result = second.resume(state)

    assert result.ok and result.content == "all good"
    assert calls == ["x", "a", "b"]                     # 恢复时一个工具都没有重新执行
    sent = llm.requests[0]
    assert [m for m in sent if m["role"] == "user"][0]["content"] == "fix the bug"   # 原始 prompt 只有一份
    assert sum(1 for m in sent if m.get("content") == "fix the bug") == 1
    tool_results = {m["tool_call_id"]: m["content"] for m in sent if m["role"] == "tool"}
    assert tool_results == {"x": "result-x", "a": "result-a", "b": INTERRUPTED_RESULT, "c": NOT_EXECUTED_RESULT}
    assert sent[-1] == {"role": "user", "content": RESUME_NOTICE}


def test_resume_tells_model_when_workspace_was_reset(tmp_path, isolated_bus):
    events = []
    _writer(tmp_path, events)(0, [Message("user", "go"),
                                  Message("assistant", "", tool_calls=[ToolCall("a", "work", {})]),
                                  Message("tool", "ok", tool_call_id="a")])
    state = load_resume(_resume_file(tmp_path, tmp_path / events[0]["file"], workspace_reset=True))
    llm = RecordingLLM([_end()])
    LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5).resume(state)
    assert llm.requests[0][-1] == {"role": "user", "content": RESUME_NOTICE_RESET}


def test_step_budget_is_shared_across_attempts(tmp_path, isolated_bus):
    """max_steps 是整个任务的预算：检查点在第 4 步，max_steps=5 → 恢复后已经没有步数了。"""
    events = []
    _writer(tmp_path, events)(4, [Message("user", "go"),
                                  Message("assistant", "", tool_calls=[ToolCall("a", "work", {})]),
                                  Message("tool", "ok", tool_call_id="a")])
    state = load_resume(_resume_file(tmp_path, tmp_path / events[0]["file"]))
    llm = RecordingLLM([])
    result = LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5).resume(state)
    assert result.reason == "max_steps"
    assert llm.requests == []                            # 一次 LLM 调用都没发


# ---------- 追问（多轮对话）：resume 文件带 follow_up ----------

def _finished_turn(tmp_path, events, step=3):
    """上一轮正常结束时写的那份检查点：最后一条是不再调工具的 assistant 回复。"""
    _writer(tmp_path, events)(step, [Message("user", "write slugify"),
                                     Message("assistant", "", tool_calls=[ToolCall("a", "work", {})]),
                                     Message("tool", "ok", tool_call_id="a"),
                                     Message("assistant", "slugify is done")])
    return tmp_path / events[-1]["file"]


def test_follow_up_appends_user_message_without_crash_notice(tmp_path, isolated_bus):
    events = []
    state = load_resume(_resume_file(tmp_path, _finished_turn(tmp_path, events), follow_up="also handle _"))
    assert state.follow_up == "also handle _"
    llm = RecordingLLM([_end("handled")])
    result = LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5).resume(state)

    assert result.ok and result.content == "handled"
    sent = llm.requests[0]
    assert sent[-2] == {"role": "assistant", "content": "slugify is done"}   # 上一轮的最终回复在历史里
    assert sent[-1] == {"role": "user", "content": "also handle _"}          # 新消息原样追加，没有崩溃提示
    assert not any(m.get("content") in (RESUME_NOTICE, RESUME_NOTICE_RESET) for m in sent)


def test_follow_up_restarts_step_budget(tmp_path, isolated_bus):
    """上一轮停在第 4 步、max_steps=5：崩溃恢复已经没步数了（见上面），追问是新的一轮，从 0 开始。"""
    events = []
    state = load_resume(_resume_file(tmp_path, _finished_turn(tmp_path, events, step=4), follow_up="more"))
    llm = RecordingLLM([_tool_use("b"), _end()])
    result = LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5,
                       checkpoint=_writer(tmp_path, events, start_seq=state.seq)).resume(state)
    assert result.ok
    assert len(llm.requests) == 2
    # 新一轮的检查点：seq 接着上一份（1 → 2、3），step 从 0 开始
    assert [(e["seq"], e["step"]) for e in events[1:]] == [(2, 0), (3, 1)]


def test_follow_up_after_interrupted_turn_says_so(tmp_path, isolated_bus):
    """上一轮没正常结束（最后是没结果的工具调用）：补齐工具结果，新消息前加一句说明。"""
    events = []
    _writer(tmp_path, events)(1, [Message("user", "go"),
                                  Message("assistant", "", tool_calls=[ToolCall("a", "work", {})])])
    state = load_resume(_resume_file(tmp_path, tmp_path / events[0]["file"], follow_up="tests failed, look"))
    llm = RecordingLLM([_end()])
    LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5).resume(state)
    sent = llm.requests[0]
    assert sent[-2] == {"role": "tool", "tool_call_id": "a", "content": INTERRUPTED_RESULT}
    assert sent[-1] == {"role": "user", "content": f"{FOLLOW_UP_AFTER_INTERRUPT}\n\ntests failed, look"}


def test_follow_up_with_workspace_reset_says_so(tmp_path, isolated_bus):
    events = []
    state = load_resume(_resume_file(tmp_path, _finished_turn(tmp_path, events),
                                     workspace_reset=True, follow_up="continue"))
    llm = RecordingLLM([_end()])
    LeadAgent(llm, _registry(tmp_path, lambda **kw: "ok"), max_steps=5).resume(state)
    assert llm.requests[0][-1] == {"role": "user", "content": f"{FOLLOW_UP_RESET}\n\ncontinue"}


@pytest.mark.parametrize("bad", ["", "   ", 42, ["x"]])
def test_bad_follow_up_is_resume_error(tmp_path, bad):
    events = []
    path = _resume_file(tmp_path, _finished_turn(tmp_path, events))
    doc = json.loads(path.read_text())
    doc["follow_up"] = bad
    path.write_text(json.dumps(doc))
    with pytest.raises(ResumeError):
        load_resume(path)


def test_resumed_event_reports_follow_up(tmp_path, isolated_bus):
    events = []
    path = _resume_file(tmp_path, _finished_turn(tmp_path, events), follow_up="more")
    buf = io.StringIO()
    obs = JsonlObserver(buf)
    code = execute(lambda state: LeadAgent(ScriptedLLM([_end()]), _registry(tmp_path, lambda **kw: "ok"),
                                           max_steps=5, observer=obs),
                   "", obs, load_resume_state=lambda: load_resume(path))
    assert code == EXIT_CODES["completed"]
    resumed = next(e for e in _events(buf) if e["type"] == "resumed")
    assert resumed["follow_up"] is True


# ---------- resume 文件读不出来 → config_error（退出码 4），不悄悄从头开始 ----------

@pytest.mark.parametrize("content", [
    None,                                                # 文件不存在
    "{not json",
    json.dumps({"checkpoint": {"format": 99, "seq": 1, "step": 0, "messages": []}}),
    json.dumps({"checkpoint": {"format": 1, "seq": 1, "step": 0, "messages": []}}),   # 没有消息
    json.dumps({"checkpoint": {"format": 1, "seq": 1, "step": 0, "messages": [{"content": "缺 role"}]}}),
    json.dumps({"checkpoint": {"format": 1, "seq": 1, "step": 0, "messages": [{"role": "robot", "content": "x"}]}}),
])
def test_bad_resume_file_is_config_error(tmp_path, content):
    path = tmp_path / "resume.json"
    if content is not None:
        path.write_text(content)
    with pytest.raises(ResumeError):
        load_resume(path)

    buf = io.StringIO()
    obs = JsonlObserver(buf)

    def build(state):
        pytest.fail("resume 文件读不出来时不应该构建 agent")
    assert execute(build, "", obs, load_resume_state=lambda: load_resume(path)) == EXIT_CODES["config_error"]
    last = _events(buf)[-1]
    assert (last["type"], last["reason"]) == ("run_finished", "config_error")


# ---------- 子进程：真实的 `rove run --resume`，相对路径按工作区解析 ----------

def test_cli_resume_reads_relative_path_from_workspace(tmp_path):
    ws = tmp_path / "ws"                                 # 工作区和 cwd 故意不同：相对路径必须按工作区解析
    other = tmp_path / "elsewhere"
    other.mkdir()
    events = []
    _writer(ws, events, start_seq=6)(2, [Message("user", "go")])
    _resume_file(ws, ws / events[0]["file"])

    with socket.socket() as s:                           # 没人监听的端口：恢复成功后第一次调 LLM 就失败
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    p = _rove_run("--resume", ".rove/resume.json", cwd=other,
                  env_overrides={"ROVE_WORKSPACE": str(ws),
                                 "LLM_BASE_URL": f"http://127.0.0.1:{port}", "LLM_TIMEOUT": "2"})
    out, _ = p.communicate(timeout=60)
    events_out = _assert_pure_jsonl(out)
    resumed = next(e for e in events_out if e["type"] == "resumed")
    assert (resumed["seq"], resumed["step"], resumed["workspace_reset"]) == (7, 2, False)
    assert events_out[0]["resume"] == ".rove/resume.json"
    assert p.returncode == 3                             # 读档成功，失败在 LLM 不可达
