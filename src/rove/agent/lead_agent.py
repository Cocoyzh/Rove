import json
import time
from dataclasses import dataclass
from typing import Callable, List, Literal, Optional
from rich.console import Console
from rove.tools.registry import ToolRegistry
from rove.context.system_prompt import SYSTEM_PROMPT, TEAM_PROMPT
from rove.context.compaction import run_pipeline, reactive_compact, MAX_REACTIVE_RETRIES, compact_history
from rove.context.memory import MEMORY
from rove.team.message_bus import BUS
from rove.tools.background import bg_manager
from rove.llm.types import LLMResponse, LLMRequest
from rove.llm.adapters import BaseLLMAdapter
from rove.agent.messages import Message
from rove.agent.checkpoint import ResumeState, follow_up_message, repair_pending_tool_calls, resume_notice
from rove.agent.observers import RunObserver, RichObserver

console = Console()
err_console = Console(stderr=True)

StopKind = Literal["completed", "max_steps", "max_tokens", "refusal", "unexpected_stop"]

# LLM 的 stop_reason → run 的结束原因；不在表里的一律算 unexpected_stop（fail closed）
_STOP_REASONS: dict[str, StopKind] = {
    "end_turn": "completed",
    "max_tokens": "max_tokens",
    "refusal": "refusal",
}


@dataclass(frozen=True)
class RunResult:
    """一次 run 正常返回时的结果。抛异常的情况（超时、鉴权失败等）由调用方分类。"""
    content: str
    reason: StopKind
    detail: str = ""

    @property
    def ok(self) -> bool:
        return self.reason == "completed"


def _store_l4_summary(summary: str) -> None:
    """L4/应急压缩的摘要沉淀进长期记忆（Issue #4：压缩与记忆联动）。"""
    MEMORY.long_term.store("episodic", f"summary_{int(time.time())}", summary[:2000])


def _build_system_prompt(query: str, team: bool = False) -> str:
    """System Prompt = 核心指令（+ 团队段）+ 记忆块（工作记忆 + 长期记忆检索）。"""
    prompt = f"{SYSTEM_PROMPT}\n{TEAM_PROMPT}" if team else SYSTEM_PROMPT
    memory_block = MEMORY.build_system_context(query)
    if memory_block:
        return f"{prompt}\n\n{memory_block}"
    return prompt


class LeadAgent:
    def __init__(self, llm: BaseLLMAdapter, registry: ToolRegistry, max_steps: int = 50,
                 observer: RunObserver | None = None,
                 checkpoint: Optional[Callable[[int, List[Message]], None]] = None):
        self.llm = llm
        # 每个工具结果写进历史后调用一次 checkpoint(step, messages)；headless 用它存检查点
        self.checkpoint = checkpoint
        self.observer = observer or RichObserver(console)
        self.registry = registry
        self.max_steps = max_steps
        self.messages: List[Message] = []
        self.tools = registry.get_schemas()
        self.team = any(t["name"] == "spawn_teammate" for t in self.tools)
        self._conv_start_input = self.llm.total_input_tokens
        self._conv_start_output = self.llm.total_output_tokens

    def reset(self) -> None:
        """清空对话历史，开始新会话。工作记忆快照归档进长期记忆（轻量反思）。"""
        MEMORY.archive_working_memory()
        self.messages = []
        self._conv_start_input = self.llm.total_input_tokens
        self._conv_start_output = self.llm.total_output_tokens

    @property
    def conv_input_tokens(self) -> int:
        return self.llm.total_input_tokens - self._conv_start_input

    @property
    def conv_output_tokens(self) -> int:
        return self.llm.total_output_tokens - self._conv_start_output

    def compact(self) -> None:
        if not self.messages:
            console.print("[dim]没有可压缩的对话[/dim]")
            return
        self.messages[:] = compact_history(self.llm, self.messages, on_summary=_store_l4_summary)

    def run(self, query: str) -> RunResult:
        self.messages.append(Message(role="user", content=query))
        return self._loop(query, start_step=0)

    def resume(self, state: ResumeState) -> RunResult:
        """从检查点接着跑。两种情况：

        - 崩溃恢复（follow_up 为空）：补齐中断的工具结果，提醒模型检查工作区，步数接着算。
        - 追问（follow_up 不为空）：上一轮的历史后面追加用户的新消息，开始新的一轮，步数从 0 算。
          max_steps 是"一轮"的预算：否则聊几轮之后，一个新问题一步都跑不了。
        """
        self.messages = list(state.messages)
        last = self.messages[-1]
        # 上一轮正常结束 = 最后一条是不再调工具的 assistant 回复（一轮结束时写的那份检查点就是这样）
        previous_finished = last.role == "assistant" and not last.tool_calls
        repaired = repair_pending_tool_calls(self.messages)
        if repaired:
            err_console.print(f"[yellow]⚠ 恢复：{len(repaired)} 个工具调用没有结果，已补合成结果 {repaired}[/yellow]")
        if state.follow_up is not None:
            self.messages.append(follow_up_message(state.follow_up, workspace_reset=state.workspace_reset,
                                                   previous_finished=previous_finished))
            # step 0 时 query 用于检索记忆：用新问题检索
            return self._loop(state.follow_up, start_step=0)
        self.messages.append(resume_notice(state.workspace_reset))
        # query 只在 step 0 用于检索记忆；恢复时 start_step > 0，用不到原始 query
        return self._loop("", start_step=state.step + 1)

    def _loop(self, query: str, start_step: int) -> RunResult:
        rounds_since_todo = 0   # 记录多少轮没使用Todo Manager
        reminder_cooldown = 0   # 提醒退避冷却计数
        reactive_retries = 0    # 应急压缩重试计数
        total_input_tokens = 0
        total_output_tokens = 0

        try:
            # 恢复时从 start_step 开始：max_steps 是整个任务的预算，跨 attempt 累计
            for step in range(start_step, self.max_steps):
                inbox = BUS.read_inbox('lead')
                if inbox:
                    self.messages.append(Message(role="user",
                                                 content=f"<inbox>{json.dumps(inbox, indent=2)}</inbox>"))
                notifs = bg_manager.drain_notifications()
                if notifs:
                    notif_text = "\n".join(
                        f"[bg:{n['task_id']}] {n['status']}: {n['result']}" for n in notifs
                    )
                    self.messages.append(Message(role="user",
                                                 content=f"<background-results>\n{notif_text}\n</background-results>"))

                run_pipeline(self.llm, self.messages, on_summary=_store_l4_summary)

                try:
                    request = LLMRequest(messages=self.messages, tools=self.tools,
                                         max_tokens=8000,
                                         system_prompt=_build_system_prompt(query if step == 0 else "", self.team))
                    response: LLMResponse = self.llm.stream(request, on_text=self.observer.on_text_delta)
                    self.observer.on_assistant_message(response.content)
                    if response.usage:
                        total_input_tokens += response.usage.input_tokens
                        total_output_tokens += response.usage.output_tokens
                    reactive_retries = 0
                except Exception as e:
                    if ("prompt_too_long" in str(e).lower() or "too many tokens" in str(e).lower()) \
                            and reactive_retries < MAX_REACTIVE_RETRIES:
                        self.observer.on_compaction()
                        self.messages[:] = reactive_compact(self.llm, self.messages)
                        reactive_retries += 1
                        continue  # 重试当前 step
                    raise

                self.messages.append(Message(role="assistant",
                                             content=response.content,
                                             tool_calls=response.tool_calls))

                if response.stop_reason != "tool_use":
                    # 一轮结束也存一份：最后这段回复后面没有工具结果，不存的话下一轮的历史里没有它
                    if self.checkpoint is not None:
                        self.checkpoint(step, self.messages)
                    reason = _STOP_REASONS.get(response.stop_reason, "unexpected_stop")
                    detail = "" if reason == "completed" else f"stop_reason={response.stop_reason}"
                    if reason == "unexpected_stop":
                        err_console.print(f"[yellow]⚠ 未知的 stop_reason={response.stop_reason!r}，按失败处理[/yellow]")
                    return RunResult(response.content, reason, detail)

                used_todo = False

                for tool in response.tool_calls:
                    self.observer.on_tool_call(tool)

                    outcome = self.registry.run(tool.tool_name, tool.tool_args)
                    self.observer.on_tool_result(tool, outcome.content, outcome.is_error, outcome.error_kind)

                    self.messages.append(Message(role="tool",
                                                 tool_call_id=tool.tool_id,
                                                 content=outcome.content))
                    if self.checkpoint is not None:
                        self.checkpoint(step, self.messages)

                    if tool.tool_name == "todo":
                        used_todo = True

                if used_todo:
                    rounds_since_todo = 0
                    reminder_cooldown = 0
                else:
                    rounds_since_todo += 1
                    if reminder_cooldown > 0:
                        reminder_cooldown -= 1
                    elif rounds_since_todo >= 4:
                        self.messages.append(Message(
                            role="user",
                            content="<reminder>If your plan has evolved or the current subtask is completed, please update your todos. Otherwise continue your work.</reminder>"
                        ))
                        reminder_cooldown = 6

            return RunResult("", "max_steps", f"max_steps={self.max_steps} exceeded before the agent finished")
        finally:
            self.observer.on_usage(total_input_tokens, total_output_tokens)