"""Claude Code adapter with task instructions supplied through stdin."""
from harbor.agents.installed.claude_code import ClaudeCode as HarborClaudeCode

from .prompt_stdin import PromptStdinMixin


class ClaudeCode(PromptStdinMixin, HarborClaudeCode):
    _stdin_launch = "claude --verbose --output-format=stream-json "
    _stdin_output = "/logs/agent/claude-code.txt"
    _stdin_argument = ""
