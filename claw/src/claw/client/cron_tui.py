import sys
import termios
import tty

from rich.console import Console
from rich.table import Table

from claw.client.api import ClawClient

console = Console()


def _read_key() -> str:
    """Read a single keypress without requiring Enter."""
    fd = sys.stdin.fileno()
    old = termios.tcgetattr(fd)
    try:
        tty.setraw(fd)
        ch = sys.stdin.read(1)
    finally:
        termios.tcsetattr(fd, termios.TCSADRAIN, old)
    return ch


async def run_cron_tui():
    client = ClawClient()
    try:
        while True:
            await _show_jobs(client)
            console.print("\n\\[a]dd  \\[t]oggle  \\[d]elete  \\[q]uit")
            console.print()

            key = _read_key().lower()

            if key in ("q", "\x03"):  # q or Ctrl+C
                break
            elif key == "a":
                console.print()
                await _add_job(client)
            elif key == "t":
                console.print()
                await _toggle_job(client)
            elif key == "d":
                console.print()
                await _delete_job(client)
    except (EOFError, KeyboardInterrupt):
        pass
    finally:
        await client.close()
        console.print()


async def _show_jobs(client: ClawClient):
    try:
        jobs = await client.list_cron_jobs()
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
        return

    console.print()
    if not jobs:
        console.print("[dim]No cron jobs configured.[/dim]")
        return

    table = Table(title="Cron Jobs")
    table.add_column("#", style="dim", width=3)
    table.add_column("Name", style="bold")
    table.add_column("Agent")
    table.add_column("Schedule")
    table.add_column("Enabled")
    table.add_column("Prompt", max_width=40)
    table.add_column("Last Run", style="dim")
    table.add_column("Next Run", style="dim")

    for i, j in enumerate(jobs, 1):
        enabled = "[green]yes[/green]" if j["enabled"] else "[red]no[/red]"
        prompt = j["prompt"][:40] + "..." if len(j["prompt"]) > 40 else j["prompt"]
        last_run = j["last_run_at"][:19] if j["last_run_at"] else "-"
        next_run = j["next_run_at"][:19] if j["next_run_at"] else "-"
        table.add_row(
            str(i),
            j["name"],
            j["agent_id"],
            j["schedule"],
            enabled,
            prompt,
            last_run,
            next_run,
        )

    console.print(table)


async def _add_job(client: ClawClient):
    console.print("[bold]Add Cron Job[/bold]")
    try:
        name = console.input("  Name: ").strip()
        if not name:
            return
        agent_id = console.input("  Agent ID: ").strip()
        if not agent_id:
            return
        schedule = console.input("  Schedule (cron, e.g. '*/5 * * * *'): ").strip()
        if not schedule:
            return
        prompt = console.input("  Prompt: ").strip()
        if not prompt:
            return

        result = await client.create_cron_job(name, agent_id, prompt, schedule)
        console.print(f"[green]Created job {result['id'][:8]}[/green]")
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")


async def _toggle_job(client: ClawClient):
    jobs = await client.list_cron_jobs()
    if not jobs:
        console.print("[dim]No jobs to toggle.[/dim]")
        return

    try:
        idx = int(console.input("  Job # to toggle: ").strip()) - 1
        if 0 <= idx < len(jobs):
            job = jobs[idx]
            new_enabled = not job["enabled"]
            await client.update_cron_job(job["id"], enabled=new_enabled)
            state = "enabled" if new_enabled else "disabled"
            console.print(f"[green]{job['name']} {state}[/green]")
        else:
            console.print("[red]Invalid number[/red]")
    except (ValueError, IndexError):
        console.print("[red]Invalid input[/red]")
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")


async def _delete_job(client: ClawClient):
    jobs = await client.list_cron_jobs()
    if not jobs:
        console.print("[dim]No jobs to delete.[/dim]")
        return

    try:
        idx = int(console.input("  Job # to delete: ").strip()) - 1
        if 0 <= idx < len(jobs):
            job = jobs[idx]
            confirm = console.input(f"  Delete '{job['name']}'? [y/N]: ").strip().lower()
            if confirm == "y":
                await client.delete_cron_job(job["id"])
                console.print(f"[green]Deleted {job['name']}[/green]")
        else:
            console.print("[red]Invalid number[/red]")
    except (ValueError, IndexError):
        console.print("[red]Invalid input[/red]")
    except Exception as e:
        console.print(f"[red]Error:[/red] {e}")
