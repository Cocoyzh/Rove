from rove.agent.lead_agent import LeadAgent
from rove.tools.defaults import build_default_registry
from rove.tools.skills import SkillLoader
from rove.team.task_board import TaskManager
from rove.paths import SKILL_DIR, TASK_DIR, TEAM_DIR
from rove.security.permissions import APPROVAL_MANAGER, VALID_APPROVAL_MODES
from rove.team.teammates import TeammateManager
from rich.console import Console
from rove.llm.adapters import AnthropicLLMAdapter, BaseLLMAdapter, parse_context_window_env
from rove.llm.metering import USAGE_METER, summarize_usage
from rove.context.compaction import L1_WATERMARK_RATIO, L2_WATERMARK_RATIO, L4_WATERMARK_RATIO
import readline
import os
import sys
from dotenv import load_dotenv

readline.parse_and_bind("set bind-tty-special-chars off")
readline.parse_and_bind("set input-meta on")
readline.parse_and_bind("set output-meta on")
readline.parse_and_bind("set convert-meta off")

console = Console()

PROMPT = "\001\033[1;36m\002Rove >>\001\033[0m\002 "

def _fmt_ratio(ratio: float | None) -> str:
    return f"{ratio * 100:.1f}%" if ratio is not None else "N/A"


def show_context(lead: LeadAgent, llm: BaseLLMAdapter) -> None:
    console.rule("[bold cyan]Context[/bold cyan]", style="cyan")
    source = getattr(llm, "context_window_source", "unknown")
    window = llm.context_window
    console.print(f"Context window  {window:,} tokens [dim](source: {source})[/dim]")
    console.print(
        f"压缩水位        L2 {int(window * L2_WATERMARK_RATIO):,} ({int(L2_WATERMARK_RATIO * 100)}%)"
        f" · L1 {int(window * L1_WATERMARK_RATIO):,} ({int(L1_WATERMARK_RATIO * 100)}%)"
        f" · L4 {int(window * L4_WATERMARK_RATIO):,} ({int(L4_WATERMARK_RATIO * 100)}%)"
    )
    used = llm.last_input_tokens
    pct = used / window * 100 if window else 0
    console.print(f"上次 API 实际   {used:,} tokens ({pct:.1f}%)")
    console.print(f"消息数          {len(lead.messages)}")

    meta = lead.last_request_meta
    if meta:
        console.print(
            f"前缀哈希        system={meta['system_hash']} · memory={meta['memory_hash']} · tools={meta['tools_hash']}"
            f" [dim](step {meta['step']})[/dim]"
        )
        if meta["actual_input_tokens"] is not None:
            console.print(
                f"上次缓存明细    uncached={meta['uncached_input_tokens']:,}"
                f" · read={meta['cache_read_tokens']:,}"
                f" · write={meta['cache_write_tokens']:,}"
                f" · hit={_fmt_ratio(meta['cache_hit_ratio'])}"
            )

    breakdown = lead.last_breakdown
    if breakdown:
        total = breakdown.total_estimated_tokens
        console.print(f"[cyan]上次请求估算构成[/cyan] [dim](本地估算，共 {total:,} tokens)[/dim]")
        for label, value in (
            ("system", breakdown.system_tokens),
            ("memory", breakdown.memory_tokens),
            ("tools", breakdown.tools_tokens),
            ("user", breakdown.user_tokens),
            ("assistant", breakdown.assistant_tokens),
            ("tool_result", breakdown.tool_result_tokens),
        ):
            share = value / total * 100 if total else 0
            console.print(f"  {label:<12}  {value:>8,} ({share:4.1f}%)")

    events = lead.compaction_events
    if events:
        console.print(f"[cyan]压缩记录[/cyan] [dim](共 {len(events)} 次，显示最近 5 次)[/dim]")
        for ev in events[-5:]:
            console.print(
                f"  {ev.layer:<8}  {ev.before_tokens:,} → {ev.after_tokens:,} tokens"
                f" · {ev.before_messages} → {ev.after_messages} msgs"
                + (f" [dim]({ev.detail})[/dim]" if ev.detail else "")
            )


def show_status(lead: LeadAgent, llm: BaseLLMAdapter) -> None:
    console.rule("[bold cyan]Status[/bold cyan]", style="cyan")
    source = getattr(llm, "context_window_source", "unknown")
    console.print(f"[cyan]Model[/cyan]           {llm.model}")
    console.print(f"[cyan]Context window[/cyan]  {llm.context_window:,} tokens [dim](source: {source})[/dim]")
    console.print("[cyan]Session[/cyan]")
    console.print(f"  消息数          {len(lead.messages)}")
    console.print(f"  消耗 In/Out     {lead.conv_input_tokens:,} / {lead.conv_output_tokens:,}")
    console.print(f"  压缩次数        {len(lead.compaction_events)}")
    console.print("[cyan]Global[/cyan]")
    console.print(f"  调用次数        {llm.call_count}")
    console.print(f"  消耗 In/Out     {llm.total_input_tokens:,} / {llm.total_output_tokens:,}")

    summary = summarize_usage(USAGE_METER.snapshot())
    if summary["calls"] > 0:
        console.print("[cyan]Meter (含主循环/子代理/压缩)[/cyan]")
        console.print(
            f"  总调用/命中率   {summary['calls']} 次 · hit={_fmt_ratio(summary['cache_hit_ratio'])}"
        )
        console.print(
            f"  Token 明细      uncached={summary['input_tokens']:,}"
            f" · read={summary['cache_read_tokens']:,}"
            f" · write={summary['cache_write_tokens']:,}"
            f" · out={summary['output_tokens']:,}"
        )
        if len(summary["by_model"]) > 1:
            for model, item in summary["by_model"].items():
                console.print(
                    f"    - {model}: {item['calls']} 次 · hit={_fmt_ratio(item['cache_hit_ratio'])}"
                    f" · in={item['total_input_tokens']:,} · out={item['output_tokens']:,}"
                )


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "run":
        from rove.cli.headless import main as run_main
        sys.exit(run_main(sys.argv[2:]))

    # 只有交互模式读 .env。headless 的配置只来自调用方给的 env：
    # 在模块顶层 load_dotenv 会让调用方的 env 白名单失效（find_dotenv 甚至可能从工作区往上找到别人的 .env）
    load_dotenv()

    skill_loader = SkillLoader(SKILL_DIR)
    task_manager = TaskManager(TASK_DIR)

    try:
        ctx_override = parse_context_window_env("LLM_CONTEXT_WINDOW")
    except ValueError as e:
        console.print(f"[red]✗ 配置错误: {e}[/red]")
        sys.exit(1)
    llm = AnthropicLLMAdapter(
        model=os.getenv("LLM_MODEL_ID"),
        api_key=os.getenv("LLM_API_KEY"),
        base_url=os.getenv("LLM_BASE_URL"),
        timeout=int(os.getenv("LLM_TIMEOUT", "60")),
        context_window=ctx_override,
        context_window_source="env:LLM_CONTEXT_WINDOW" if ctx_override is not None else None,
    )

    team_manager = TeammateManager(TEAM_DIR, task_manager, llm)

    registry = build_default_registry(
        skill_loader=skill_loader,
        task_manager=task_manager,
        team_manager=team_manager,
    )

    lead = LeadAgent(llm, registry, 50)
    while True:
        query = APPROVAL_MANAGER.read_input(PROMPT)
        if query.strip().lower() in ("q", "exit", ""):
            break
        if query.strip() == "/team":
            print(team_manager.list_all())
            continue
        if query.strip() == "/new":
            lead.reset()
            console.print("[dim]✦ 新会话已开始，历史已清空[/dim]")
            continue
        if query.strip() == "/compact":
            lead.compact()
            continue
        if query.strip() == "/status":
            show_status(lead, llm)
            continue
        if query.strip() == "/context":
            show_context(lead, llm)
            continue
        if query.strip() == "/mode" or query.strip().startswith("/mode "):
            policy = registry.permission_policy
            parts = query.strip().split(maxsplit=1)
            if len(parts) == 1:
                console.print(f"[cyan]当前权限模式[/cyan] {policy.approval_mode.value} "
                              f"[dim](可选: strict / workspace / full_access)[/dim]")
                continue
            mode_value = parts[1].strip().lower()
            mode = VALID_APPROVAL_MODES.get(mode_value)
            if mode is None:
                console.print(f"[red]未知模式 {mode_value!r}[/red] [dim](可选: strict / workspace / full_access)[/dim]")
                continue
            policy.set_approval_mode(mode)
            console.print(f"[cyan]✦ 权限模式已切换[/cyan] {mode.value}")
            continue
        result = lead.run(query)
        if not result.ok:
            console.print(f"[red]✗ {result.reason}[/red] [dim]{result.detail}[/dim]")
        elif not result.content.strip():
            console.print("[dim](empty response)[/dim]")

if __name__ == "__main__":
    main()
