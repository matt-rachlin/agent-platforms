import asyncio

from .base import Tool, ToolResult

MAX_OUTPUT = 10_000


class ShellTool(Tool):
    def __init__(self, working_dir: str = "."):
        self._working_dir = working_dir

    @property
    def name(self) -> str:
        return "shell"

    @property
    def requires_approval(self) -> bool:
        return True

    @property
    def description(self) -> str:
        return (
            "Execute a shell command in the agent's working directory and return its "
            "combined stdout and stderr output. Use this tool when you need to run CLI "
            "commands, install packages, invoke build tools, run scripts, or interact "
            "with the operating system. Commands run via bash in a subprocess. Output is "
            "truncated to 10,000 characters. Returns a ToolResult with success=true when "
            "the exit code is 0, or success=false with the exit code in the error field. "
            "Returns an error if the command exceeds the timeout or if no command is provided."
        )

    @property
    def parameters_schema(self) -> dict:
        return {
            "type": "object",
            "properties": {
                "command": {
                    "type": "string",
                    "description": (
                        "The shell command to execute as a string. Passed to bash via "
                        "subprocess. Can include pipes, redirects, and chained commands. "
                        "Must not be empty."
                    ),
                },
                "timeout": {
                    "type": "integer",
                    "description": (
                        "Maximum time in seconds to wait for the command to complete. "
                        "If the command exceeds this duration it is killed and an error "
                        "is returned. Defaults to 30. Must be a positive integer."
                    ),
                    "default": 30,
                },
            },
            "required": ["command"],
        }

    async def execute(self, params: dict) -> ToolResult:
        command = params.get("command", "")
        timeout = params.get("timeout", 30)

        if not command:
            return ToolResult(success=False, output="", error="No command provided")

        try:
            proc = await asyncio.create_subprocess_shell(
                command,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=self._working_dir,
            )
            stdout, stderr = await asyncio.wait_for(proc.communicate(), timeout=timeout)

            output = stdout.decode(errors="replace")
            err_output = stderr.decode(errors="replace")

            combined = output
            if err_output:
                combined += f"\n[stderr]\n{err_output}"

            if len(combined) > MAX_OUTPUT:
                combined = combined[:MAX_OUTPUT] + f"\n... (truncated at {MAX_OUTPUT} chars)"

            return ToolResult(
                success=proc.returncode == 0,
                output=combined,
                error=f"Exit code {proc.returncode}" if proc.returncode != 0 else None,
            )
        except TimeoutError:
            return ToolResult(success=False, output="", error=f"Command timed out after {timeout}s")
