"""步骤级检查点：每个工具结果写进消息历史后存一份，进程被杀后可以 `rove run --resume` 接着跑。

和平台的约定（headless 模式）：
- 检查点文件：工作区内 `.rove/checkpoints/ckpt-<seq>.json`，先写临时文件再 rename，读到的一定是完整文件
- 写完发一条 `checkpoint` 事件（seq / step / file / sha256 / bytes），file 是相对工作区的路径
- 平台把检查点存进数据库；重派时写 `.rove/resume.json` = {"checkpoint": <检查点内容>, "workspace_reset": bool, ...}
  然后用 `--resume .rove/resume.json` 启动
- 多轮对话（平台 P0.5）：用户在上一轮结束后追问时，平台同样写 resume.json，多一个 "follow_up": <用户的新消息>。
  这时不是"崩溃后接着跑"，而是"在上一轮的历史后面追加一条用户消息，开始新的一轮"：不插崩溃提示，步数从 0 重新算
- 一轮结束（模型不再调工具）时也写一份检查点：否则最后那段回复不在任何检查点里，下一轮看不到

只存消息历史和步数。文件改动留在工作区里（平台负责复制），所以两者可能差一个工具调用：
恢复时提醒模型先检查工作区。
"""
import hashlib
import json
import os
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional

from rich.console import Console

from rove.agent.messages import Message, ToolCall

FORMAT = 1
KEEP_ON_DISK = 3   # 磁盘上只留最近几份；正式存档在平台的数据库里

err_console = Console(stderr=True)

INTERRUPTED_RESULT = (
    "Error: this tool call was interrupted because the run crashed. "
    "It may have partially or fully executed. Inspect the workspace before retrying it."
)
NOT_EXECUTED_RESULT = (
    "Error: this tool call was not executed because the run crashed before reaching it."
)
RESUME_NOTICE = (
    "<resume>The previous run was interrupted and has been resumed from a checkpoint. "
    "Workspace files may contain changes made after the checkpoint, including partial edits "
    "from the interrupted tool call. Before continuing, inspect the workspace "
    "(e.g. `git status` and `git diff`) and verify the state of any interrupted step.</resume>"
)
RESUME_NOTICE_RESET = (
    "<resume>The previous run was interrupted and has been resumed from a checkpoint, "
    "but the workspace was reset to the original repository: ALL file changes made so far are lost. "
    "Use the history above to redo the necessary changes, then continue the task.</resume>"
)

# 追问时附在用户消息前面的说明（只在需要时加）
FOLLOW_UP_RESET = (
    "<note>Since the last turn the workspace was reset to the original repository: ALL file changes made in "
    "earlier turns are lost. Redo whatever is needed, then handle the request below.</note>"
)
FOLLOW_UP_AFTER_INTERRUPT = (
    "<note>The previous turn ended before you finished (it failed, was cancelled, or crashed). Workspace files "
    "may contain partial changes; inspect them (e.g. `git status` and `git diff`) before continuing.</note>"
)


class ResumeError(Exception):
    """resume 文件缺失、不是合法 JSON、格式版本不认识等。"""


# ---------- 序列化 ----------

VALID_ROLES = frozenset({"user", "assistant", "tool"})


def message_from_dict(d: Dict[str, Any]) -> Message:
    # Message.__post_init__ 只校验角色和字段的搭配，不校验角色本身：未知角色会落进 user 分支被放行
    if d["role"] not in VALID_ROLES:
        raise ValueError(f"未知的消息角色: {d['role']!r}")
    tool_calls = d.get("tool_calls")
    return Message(
        role=d["role"],
        content=d.get("content"),
        tool_calls=[ToolCall(tc["tool_id"], tc["tool_name"], tc["tool_args"]) for tc in tool_calls]
        if tool_calls is not None else None,
        tool_call_id=d.get("tool_call_id"),
    )


# ---------- 写 ----------

class CheckpointWriter:
    """每次调用写一份检查点并通过 on_written 报告。写失败只告警，不让任务失败。"""

    def __init__(self, directory: Path, workspace_root: Path,
                 on_written: Callable[..., None], start_seq: int = 0):
        self.directory = directory
        self.workspace_root = workspace_root
        self.on_written = on_written
        self.seq = start_seq   # 恢复时接着上一个 attempt 的序号，文件名不会和复制过来的旧文件冲突

    def __call__(self, step: int, messages: List[Message]) -> None:
        self.seq += 1
        data = json.dumps(
            {"format": FORMAT, "seq": self.seq, "step": step,
             "messages": [m.to_dict() for m in messages]},
            ensure_ascii=False,
        ).encode("utf-8")
        path = self.directory / f"ckpt-{self.seq:06d}.json"
        tmp = path.with_suffix(".json.tmp")
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            tmp.write_bytes(data)
            os.replace(tmp, path)   # 同一目录内 rename 是原子的：要么旧状态，要么完整的新文件
        except OSError as e:
            err_console.print(f"[yellow]⚠ 检查点写入失败，跳过 seq={self.seq}: {e}[/yellow]")
            return
        self.on_written(
            seq=self.seq, step=step,
            file=str(path.relative_to(self.workspace_root)),
            sha256=hashlib.sha256(data).hexdigest(), bytes=len(data),
        )
        self._prune()

    def _prune(self) -> None:
        for old in self.directory.glob("ckpt-*.json"):
            try:
                if int(old.stem.split("-")[1]) <= self.seq - KEEP_ON_DISK:
                    old.unlink(missing_ok=True)
            except (ValueError, IndexError, OSError):
                continue


# ---------- 读 ----------

@dataclass(frozen=True)
class ResumeState:
    seq: int
    step: int                 # 检查点所在的步；恢复后从 step + 1 开始
    messages: List[Message]
    workspace_reset: bool
    follow_up: Optional[str] = None   # 不为空：这是用户的追问，开始新的一轮，而不是崩溃恢复


def load_resume(path: Path) -> ResumeState:
    try:
        doc = json.loads(path.read_text(encoding="utf-8"))
        ckpt = doc["checkpoint"]
        if ckpt.get("format") != FORMAT:
            raise ResumeError(f"不认识的检查点格式: {ckpt.get('format')!r}（支持 {FORMAT}）")
        seq, step = ckpt["seq"], ckpt["step"]
        if not (isinstance(seq, int) and isinstance(step, int) and step >= 0):
            raise ResumeError(f"seq / step 不合法: seq={seq!r} step={step!r}")
        messages = [message_from_dict(m) for m in ckpt["messages"]]
        follow_up = doc.get("follow_up")
        if follow_up is not None and not (isinstance(follow_up, str) and follow_up.strip()):
            raise ResumeError("follow_up 必须是非空字符串")
    except ResumeError:
        raise
    except (OSError, ValueError, KeyError, TypeError) as e:
        raise ResumeError(f"读取 resume 文件失败 {path}: {type(e).__name__}: {e}") from e
    if not messages:
        raise ResumeError("检查点里没有消息")
    return ResumeState(seq, step, messages, bool(doc.get("workspace_reset", False)), follow_up)


def repair_pending_tool_calls(messages: List[Message]) -> List[str]:
    """给没有结果的 tool_call 补合成结果，原地修改；返回补过的 call id。

    API 要求每个 tool_use 后面都有对应的 tool_result，否则直接 400。
    工具是串行执行的，所以缺结果的调用里只有第一个可能执行过（执行到一半崩溃），后面的一定没开始。
    """
    repaired: List[str] = []
    i = 0
    while i < len(messages):
        msg = messages[i]
        i += 1
        if msg.role != "assistant" or not msg.tool_calls:
            continue
        j = i
        answered = set()
        while j < len(messages) and messages[j].role == "tool":
            answered.add(messages[j].tool_call_id)
            j += 1
        missing = [tc for tc in msg.tool_calls if tc.tool_id not in answered]
        for k, tc in enumerate(missing):
            content = INTERRUPTED_RESULT if k == 0 else NOT_EXECUTED_RESULT
            messages.insert(j + k, Message(role="tool", tool_call_id=tc.tool_id, content=content))
            repaired.append(tc.tool_id)
        i = j + len(missing)
    return repaired


def resume_notice(workspace_reset: bool) -> Message:
    return Message(role="user", content=RESUME_NOTICE_RESET if workspace_reset else RESUME_NOTICE)


def follow_up_message(follow_up: str, *, workspace_reset: bool, previous_finished: bool) -> Message:
    """追问：一条用户消息。工作区被重置、或者上一轮没正常结束时，在前面加一句说明。

    合成一条而不是连着两条 user 消息：有的厂商 API 不接受连续两条同角色的消息。
    """
    if workspace_reset:
        content = f"{FOLLOW_UP_RESET}\n\n{follow_up}"
    elif not previous_finished:
        content = f"{FOLLOW_UP_AFTER_INTERRUPT}\n\n{follow_up}"
    else:
        content = follow_up
    return Message(role="user", content=content)
