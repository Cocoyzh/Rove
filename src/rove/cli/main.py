from rove.agent.lead_agent import LeadAgent
from rove.tools.defaults import build_default_registry
from rove.tools.skills import SkillLoader
from rove.team.task_board import TaskManager
from rove.paths import SKILL_DIR, TASK_DIR, TEAM_DIR
from rove.security.permissions import APPROVAL_MANAGER, VALID_APPROVAL_MODES
from rove.team.teammates import TeammateManager
from rich.console import Console
from rove.llm.adapters import AnthropicLLMAdapter, BaseLLMAdapter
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

def show_context(lead: LeadAgent, llm: BaseLLMAdapter) -> None:
    console.rule("[bold cyan]Context[/bold cyan]", style="cyan")
    console.print(f"Context window  {llm.context_window:,} tokens")
    used = llm.last_input_tokens
    pct = used / llm.context_window * 100 if llm.context_window else 0
    console.print(f"上次调用上下文  {used:,} tokens ({pct:.1f}%)")
    console.print(f"消息数          {len(lead.messages)}")


def show_status(lead: LeadAgent, llm: BaseLLMAdapter) -> None:
    console.rule("[bold cyan]Status[/bold cyan]", style="cyan")
    console.print(f"[cyan]Model[/cyan]           {llm.model}")
    console.print(f"[cyan]Context window[/cyan]  {llm.context_window:,} tokens")
    console.print("[cyan]Session[/cyan]")
    console.print(f"  消息数          {len(lead.messages)}")
    console.print(f"  消耗 In/Out     {lead.conv_input_tokens:,} / {lead.conv_output_tokens:,}")
    console.print("[cyan]Global[/cyan]")
    console.print(f"  调用次数        {llm.call_count}")
    console.print(f"  消耗 In/Out     {llm.total_input_tokens:,} / {llm.total_output_tokens:,}")


def main() -> None:
    if len(sys.argv) > 1 and sys.argv[1] == "run":
        from rove.cli.headless import main as run_main
        sys.exit(run_main(sys.argv[2:]))

    # 只有交互模式读 .env。headless 的配置只来自调用方给的 env：
    # 在模块顶层 load_dotenv 会让调用方的 env 白名单失效（find_dotenv 甚至可能从工作区往上找到别人的 .env）
    load_dotenv()

    skill_loader = SkillLoader(SKILL_DIR)
    task_manager = TaskManager(TASK_DIR)

    ctx_override = os.getenv("LLM_CONTEXT_WINDOW")
    llm = AnthropicLLMAdapter(
        model=os.getenv("LLM_MODEL_ID"),
        api_key=os.getenv("LLM_API_KEY"),
        base_url=os.getenv("LLM_BASE_URL"),
        timeout=int(os.getenv("LLM_TIMEOUT", "60")),
        context_window=int(ctx_override) if ctx_override else None,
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
