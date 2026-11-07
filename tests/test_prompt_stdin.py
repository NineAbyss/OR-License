"""Exercise prompt transport through the pinned Harbor run implementations."""
import asyncio
import json
import os
from pathlib import Path
import shlex
import sys
import tempfile
import unittest
from unittest.mock import patch

from harbor.environments.base import ExecResult
from harbor.models.agent.context import AgentContext
from harbor_integration.coding_agent.claude_code import ClaudeCode
from harbor_integration.coding_agent.codex import Codex


class RecordingEnvironment:
    default_user = "10001:10001"

    def __init__(self):
        self.commands = []
        self.uploads = []

    async def upload_file(self, source_path, target_path):
        self.uploads.append((target_path, Path(source_path).read_bytes()))

    async def exec(self, command, **kwargs):
        self.commands.append((command, kwargs))
        return ExecResult(return_code=0, stdout="", stderr="")


class ShellEnvironment(RecordingEnvironment):
    """Run only the final launch and file operations, with local stub CLIs."""
    default_user = None

    def __init__(self, root):
        super().__init__()
        self.root = root
        stub = (
            f"#!{sys.executable}\n"
            "import json, os, pathlib, sys\n"
            "print(json.dumps({'stdin': sys.stdin.buffer.read().hex(), "
            "'argv': sys.argv[1:], "
            "'cmdline': pathlib.Path('/proc/self/cmdline').read_bytes().hex(), "
            "'parent': pathlib.Path(f'/proc/{os.getppid()}/cmdline').read_bytes().hex()}))\n"
        )
        for name in ("codex", "claude"):
            executable = root / name
            executable.write_text(stub)
            executable.chmod(0o700)

    async def upload_file(self, source_path, target_path):
        await super().upload_file(source_path, target_path)
        Path(target_path).write_bytes(Path(source_path).read_bytes())
        Path(target_path).chmod(0o600)

    async def exec(self, command, **kwargs):
        await super().exec(command, **kwargs)
        if kwargs.get("user") != "root" and not any(
            prefix in command for prefix in ("codex exec ", "claude --verbose ")
        ):
            return ExecResult(return_code=0)
        for name in ("codex.txt", "claude-code.txt"):
            command = command.replace(f"/logs/agent/{name}", shlex.quote(str(self.root / name)))
        environment = {
            "PATH": f"{self.root}:/usr/bin:/bin", "HOME": str(self.root),
            **(kwargs.get("env") or {}),
        }
        process = await asyncio.create_subprocess_exec(
            "/bin/bash", "-c", command, env=environment,
            stdout=asyncio.subprocess.PIPE, stderr=asyncio.subprocess.PIPE,
        )
        try:
            stdout, stderr = await asyncio.wait_for(process.communicate(), timeout=5)
        except BaseException:
            process.kill()
            await process.wait()
            raise
        return ExecResult(return_code=process.returncode, stdout=stdout.decode(), stderr=stderr.decode())


class PromptStdinTests(unittest.IsolatedAsyncioTestCase):
    async def test_codex_prompt_is_uploaded_instead_of_in_argv(self):
        await self.check_transport(Codex, "codex exec ")

    async def test_claude_prompt_is_uploaded_instead_of_in_argv(self):
        await self.check_transport(ClaudeCode, "claude --verbose ")

    async def check_transport(self, agent_type, launch_prefix):
        prompt = "ask backtest 'quoted' \"double\" $(false) `false` \\ 中文\r\n\n"
        environment = RecordingEnvironment()
        with tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
            agent = agent_type(logs_dir=Path(directory), model_name="test/model")
            await agent.run(prompt, environment, AgentContext())
        launches = [cmd for cmd, _ in environment.commands if launch_prefix in cmd]
        self.assertEqual(len(launches), 1)
        for command, _ in environment.commands:
            self.assertNotIn("ask backtest", command)
        self.assertEqual([data for _, data in environment.uploads], [prompt.encode("utf-8")])
        path = environment.uploads[0][0]
        self.assertIn(f"< {path}", launches[0])
        self.assertNotIn("</dev/null", launches[0])
        self.assertIn("set -o pipefail;", launches[0])
        self.assertTrue(any(f"rm -f {path}" in cmd for cmd, _ in environment.commands))

    async def test_real_shell_receives_exact_bytes_without_prompt_in_process_argv(self):
        prompt = "ask backtest 随机 ' \" $(touch SHOULD_NOT_EXIST) `false` \\ \r\n\n"
        for agent_type, output in ((Codex, "codex.txt"), (ClaudeCode, "claude-code.txt")):
            with self.subTest(agent=agent_type.__name__), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                environment = ShellEnvironment(root)
                with patch.dict(os.environ, {}, clear=True):
                    agent = agent_type(logs_dir=root, model_name="test/model")
                    await agent.run(prompt, environment, AgentContext())
                result = json.loads((root / output).read_text())
                self.assertEqual(bytes.fromhex(result["stdin"]), prompt.encode())
                for key in ("cmdline", "parent"):
                    command_line = bytes.fromhex(result[key])
                    self.assertNotIn(b"ask", command_line)
                    self.assertNotIn(b"backtest", command_line)
                    self.assertNotIn(b"SHOULD_NOT_EXIST", command_line)
                self.assertFalse(Path(environment.uploads[0][0]).exists())
                if agent_type is Codex:
                    self.assertEqual(result["argv"][-2:], ["--", "-"])
                else:
                    self.assertEqual(result["argv"][-1], "--print")

    async def test_template_is_rendered_once_and_repeated_runs_have_independent_files(self):
        for agent_type in (Codex, ClaudeCode):
            with self.subTest(agent=agent_type.__name__), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                template = root / "template.j2"
                template.write_text("before[{{ instruction }}]after")
                with patch.dict(os.environ, {}, clear=True):
                    agent = agent_type(logs_dir=root, model_name="test/model", prompt_template_path=template)
                    self.assertEqual(agent.render_instruction("outside"), "before[outside]after")
                    environment = RecordingEnvironment()
                    for prompt in ("ask backtest", ""):
                        await agent.run(prompt, environment, AgentContext())
                self.assertEqual([data for _, data in environment.uploads], [b"before[ask backtest]after", b"before[]after"])
                self.assertNotEqual(environment.uploads[0][0], environment.uploads[1][0])

    async def test_launch_error_keeps_upstream_session_export_and_cleans_input(self):
        class FailingEnvironment(RecordingEnvironment):
            async def exec(self, command, **kwargs):
                await super().exec(command, **kwargs)
                if "codex exec " in command or "claude --verbose " in command:
                    return ExecResult(return_code=143, stderr="synthetic CLI failure")
                return ExecResult(return_code=0)

        for agent_type in (Codex, ClaudeCode):
            with self.subTest(agent=agent_type.__name__), tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
                environment = FailingEnvironment()
                agent = agent_type(logs_dir=Path(directory), model_name="test/model")
                with self.assertRaisesRegex(RuntimeError, "synthetic CLI failure"):
                    await agent.run("ask backtest", environment, AgentContext())
                commands = [command for command, _ in environment.commands]
                self.assertIn("rm -f " + environment.uploads[0][0], commands[-1])
                if agent_type is Codex:
                    self.assertTrue(any('cp -R "$CODEX_HOME/sessions"' in command for command in commands))
                self.assertIsNone(agent._prompt_input)

    async def test_upload_and_cleanup_failures_preserve_the_original_exception(self):
        class FailingEnvironment(RecordingEnvironment):
            async def upload_file(self, source_path, target_path):
                await super().upload_file(source_path, target_path)
                raise OSError("upload failed")

            async def exec(self, command, **kwargs):
                await super().exec(command, **kwargs)
                if "rm -f /tmp/orle_input_" in command:
                    raise OSError("cleanup failed")
                return ExecResult(return_code=0)

        for agent_type in (Codex, ClaudeCode):
            with self.subTest(agent=agent_type.__name__), tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
                agent = agent_type(logs_dir=Path(directory), model_name="test/model")
                environment = FailingEnvironment()
                with self.assertLogs(agent.logger, level="WARNING"), self.assertRaisesRegex(OSError, "upload failed"):
                    await agent.run("ask backtest", environment, AgentContext())
                self.assertFalse(any("codex exec " in command or "claude --verbose " in command for command, _ in environment.commands))
                self.assertIsNone(agent._prompt_input)

    async def test_changed_upstream_command_fails_before_execution(self):
        for agent_type in (Codex, ClaudeCode):
            with self.subTest(agent=agent_type.__name__), tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
                agent = agent_type(logs_dir=Path(directory), model_name="test/model")
                environment = RecordingEnvironment()
                # Model a Harbor upgrade with an unfamiliar output redirection.
                agent._stdin_output = "/logs/agent/changed-output.txt"
                with self.assertRaisesRegex(RuntimeError, "Unexpected Harbor prompt command"):
                    await agent.run("ask backtest", environment, AgentContext())
                self.assertEqual(environment.uploads, [])
                self.assertFalse(any("orle_input_" in command for command, _ in environment.commands))

    async def test_flags_auth_environment_and_permissions_are_preserved(self):
        for agent_type in (Codex, ClaudeCode):
            with self.subTest(agent=agent_type.__name__), tempfile.TemporaryDirectory() as directory, patch.dict(os.environ, {}, clear=True):
                kwargs = {"model_context_window": 12345, "reasoning_effort": "high"} if agent_type is Codex else {"max_turns": 7}
                agent = agent_type(
                    logs_dir=Path(directory), model_name="test/model",
                    extra_env={"OPENAI_API_KEY": "codex-test-key", "ANTHROPIC_API_KEY": "claude-test-key"},
                    **kwargs,
                )
                environment = RecordingEnvironment()
                await agent.run("ask backtest", environment, AgentContext())
                command, options = next((cmd, options) for cmd, options in environment.commands if "codex exec " in cmd or "claude --verbose " in cmd)
                if agent_type is Codex:
                    self.assertIn("model_context_window=12345", command)
                    self.assertEqual(options["env"]["OPENAI_API_KEY"], "codex-test-key")
                else:
                    self.assertIn("--max-turns 7", command)
                    self.assertEqual(options["env"]["ANTHROPIC_API_KEY"], "claude-test-key")
                self.assertTrue(any("chown 10001:10001 " in cmd and "chmod 600 " in cmd and options["user"] == "root" for cmd, options in environment.commands))


if __name__ == "__main__":
    unittest.main()
