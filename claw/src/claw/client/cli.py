import asyncio

import typer
from rich.console import Console
from rich.live import Live
from rich.markdown import Markdown
from rich.panel import Panel
from rich.spinner import Spinner

from claw.client.api import ClawClient

app = typer.Typer(name="claw", help="Claw AI assistant CLI")
console = Console()


@app.command()
def health():
    """Check service health."""

    async def _check():
        client = ClawClient()
        try:
            data = await client.health()
            status = data.pop("status")
            checks = " ".join(f"{k}={'ok' if v else 'fail'}" for k, v in data.items())
            style = "green" if status == "ok" else "yellow"
            console.print(f"[{style}]{status}[/{style}] {checks}")
        except Exception as e:
            console.print(f"[red]unreachable[/red] {e}")
        finally:
            await client.close()

    asyncio.run(_check())


@app.command("agents")
def list_agents():
    """List available agents."""

    async def _list():
        client = ClawClient()
        try:
            agents = await client.list_agents()
            for a in agents:
                console.print(f"  {a['id']:12s} {a['name']:20s} ({a['model']})")
        except Exception as e:
            console.print(f"[red]Error:[/red] {e}")
        finally:
            await client.close()

    asyncio.run(_list())


@app.command()
def chat(
    agent: str = typer.Option(None, "--agent", "-a", help="Target agent ID"),
    conversation: str = typer.Option(None, "--continue", "-c", help="Continue conversation"),
):
    """Interactive chat with Claw."""
    asyncio.run(_chat_loop(agent, conversation))


@app.command("cron")
def cron():
    """Manage scheduled cron jobs."""
    from claw.client.cron_tui import run_cron_tui

    asyncio.run(run_cron_tui())


async def _chat_with_spinner(
    client: ClawClient, message: str, **kwargs
) -> tuple[str, str, list[dict]]:
    """Call client.chat() while showing a thinking spinner."""
    result = None
    error = None

    async def do_chat():
        nonlocal result, error
        try:
            result = await client.chat(message, **kwargs)
        except Exception as e:
            error = e

    task = asyncio.create_task(do_chat())

    spinner = Spinner("dots", text="[dim]thinking...[/dim]")
    with Live(spinner, console=console, refresh_per_second=10, transient=True):
        await task

    if error:
        raise error
    return result


async def _chat_loop(agent_id: str | None, conversation_id: str | None):
    from prompt_toolkit import PromptSession
    from prompt_toolkit.history import InMemoryHistory

    client = ClawClient()
    session = PromptSession(history=InMemoryHistory())
    console.print("[dim]Claw CLI — type /quit to exit[/dim]\n")

    try:
        while True:
            try:
                user_input = await session.prompt_async("> ")
            except (EOFError, KeyboardInterrupt):
                break

            user_input = user_input.strip()
            if not user_input:
                continue
            if user_input in ("/quit", "/exit", "/q"):
                break

            try:
                routed_agent, conv_id, messages = await _chat_with_spinner(
                    client,
                    user_input,
                    agent_id=agent_id,
                    conversation_id=conversation_id,
                )
                conversation_id = conv_id

                console.print()
                for msg in messages:
                    if msg["type"] in ("tool_call", "status"):
                        console.print(f"  [dim]{msg['content']}[/dim]")
                    elif msg["type"] == "content":
                        console.print(Markdown(msg["content"]))

                console.print(Panel(f"[dim]{routed_agent}[/dim]", style="dim", expand=False))
                console.print()

            except Exception as e:
                console.print(f"[red]Error:[/red] {e}")

    finally:
        await client.close()
        console.print("[dim]Goodbye.[/dim]")


if __name__ == "__main__":
    app()
