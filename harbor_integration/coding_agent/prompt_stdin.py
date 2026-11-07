"""Keep task text out of both the agent CLI and its parent shell's argv.

Harbor 0.18.0 constructs these commands inside run(), alongside authentication
and session handling. Keep that lifecycle intact: its template hook substitutes
an opaque marker, and its execution hook replaces the marked argument with an
uploaded file on stdin. The exact command guard deliberately fails closed if a
future Harbor release changes the launch format.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
import shlex
import tempfile
from uuid import uuid4

from harbor.environments.base import BaseEnvironment
from harbor.models.agent.context import AgentContext


@dataclass
class _PromptInput:
    marker: str = field(default_factory=lambda: "orle_input_" + uuid4().hex)
    instruction: str | None = None
    remote_path: str | None = None
    dispatched: bool = False


class PromptStdinMixin:
    _stdin_launch: str
    _stdin_output: str
    _stdin_argument: str
    _prompt_input: _PromptInput | None = None

    async def run(
        self, instruction: str, environment: BaseEnvironment, context: AgentContext
    ) -> None:
        if self._prompt_input is not None:
            raise RuntimeError("Concurrent runs on one agent are not supported")
        state = _PromptInput()
        self._prompt_input = state
        try:
            await super().run(instruction, environment, context)
            if not state.dispatched:
                raise RuntimeError("Harbor did not dispatch the stdin prompt")
        finally:
            try:
                if state.remote_path is not None:
                    try:
                        await self.exec_as_root(
                            environment, command=f"rm -f {shlex.quote(state.remote_path)}"
                        )
                    except Exception:
                        self.logger.warning("Could not remove the temporary prompt file", exc_info=True)
            finally:
                self._prompt_input = None

    def render_instruction(self, instruction: str) -> str:
        rendered = super().render_instruction(instruction)
        state = self._prompt_input
        if state is None:
            return rendered
        if state.instruction is not None:
            raise RuntimeError("Harbor rendered the prompt more than once")
        state.instruction = rendered
        return state.marker

    async def exec_as_agent(
        self,
        environment: BaseEnvironment,
        command: str,
        env: dict[str, str] | None = None,
        cwd: str | None = None,
        timeout_sec: int | None = None,
    ):
        state = self._prompt_input
        if state is not None and state.marker in command:
            tail = f"-- {state.marker} 2>&1 </dev/null | tee {self._stdin_output}"
            if (
                state.instruction is None
                or state.dispatched
                or command.count(state.marker) != 1
                or self._stdin_launch not in command
                or not command.endswith(tail)
            ):
                raise RuntimeError("Unexpected Harbor prompt command; refusing argv transport")
            # upload_file transports bytes without embedding them in bash -c.
            # A neutral random filename also avoids task keywords in process argv.
            state.remote_path = "/tmp/" + state.marker
            with tempfile.TemporaryDirectory(prefix="orle-input-") as directory:
                source = Path(directory) / "input"
                source.write_bytes(state.instruction.encode("utf-8"))
                source.chmod(0o600)
                await environment.upload_file(source, state.remote_path)
            path = shlex.quote(state.remote_path)
            permissions = f"chmod 600 {path}"
            if environment.default_user is not None:
                owner = shlex.quote(str(environment.default_user))
                permissions = f"chown {owner} {path} && {permissions}"
            await self.exec_as_root(environment, command=permissions)
            command = (
                command[:-len(tail)]
                + f"{self._stdin_argument}< {path} 2>&1 | tee {self._stdin_output}"
            )
            state.dispatched = True
        return await super().exec_as_agent(
            environment, command, env=env, cwd=cwd, timeout_sec=timeout_sec
        )
