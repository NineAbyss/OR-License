from __future__ import annotations

import os
from pathlib import Path
import unittest
from unittest.mock import patch

from configs.llm_config import ModelSpec
from harbor_integration.coding_agent.task import job_config
from harbor_integration.coding_agent.launcher import _validate_agent_import


class AgentRoutingTests(unittest.TestCase):
    def config_for(self, agent_name, *, task_name="1_food1"):
        spec = ModelSpec(
            name="tested",
            model="test-model",
            api_protocol=("anthropic_messages" if agent_name == "claude-code"
                          else "openai_chat_completions"),
            api_base="https://models.example.invalid/v1",
            api_key="test-key",
            max_tokens=8192,
            context_window=123456,
            output_config={"effort": "high"},
        )
        with patch("configs.llm_config.load_model_spec", return_value=spec), \
             patch("configs.llm_config.probe_context_window", return_value=spec), \
             patch.dict(os.environ, {"ORLE_ENABLE_OPUS_FALLBACK": "0"}):
            return job_config(
                Path("/tmp/task"), Path("/tmp/run") / task_name, "routing-test",
                agent_name=agent_name, proxy_port=18086,
            )["agents"][0]

    def test_claude_routes_to_local_adapter_with_native_settings(self):
        agent = self.config_for("claude-code")
        self.assertEqual(
            agent.get("import_path"),
            "harbor_integration.coding_agent.claude_code:ClaudeCode",
        )
        self.assertIsNone(agent["name"])
        self.assertEqual(agent["model_name"], "test-model")
        self.assertEqual(agent["kwargs"]["reasoning_effort"], "high")
        self.assertEqual(agent["kwargs"]["allowed_tools"], "Bash,Read,Write,Edit")
        self.assertEqual(agent["env"]["ANTHROPIC_AUTH_TOKEN"], "${ORLE_TESTED_MODEL_API_KEY}")
        self.assertEqual(agent["env"]["ANTHROPIC_BASE_URL"], "https://models.example.invalid/v1")
        self.assertEqual(agent["env"]["CLAUDE_CODE_MAX_CONTEXT_TOKENS"], "123456")
        self.assertEqual(agent["env"]["CLAUDE_CODE_MAX_OUTPUT_TOKENS"], "8192")

    def test_codex_retains_local_adapter_and_proxy_settings(self):
        agent = self.config_for("codex")
        self.assertEqual(
            agent.get("import_path"),
            "harbor_integration.coding_agent.codex:Codex",
        )
        self.assertIsNone(agent["name"])
        self.assertEqual(agent["model_name"], "openai/test-model")
        self.assertEqual(agent["kwargs"]["model_context_window"], 123456)
        self.assertEqual(agent["kwargs"]["http_only_provider_base_url"], "http://127.0.0.1:18086/v1")
        self.assertEqual(agent["env"]["OPENAI_BASE_URL"], "http://127.0.0.1:18086/v1")
        self.assertEqual(agent["env"]["OPENAI_API_KEY"], "local-dummy-key")

    def test_claude_local_adapter_preserves_task20_isolation(self):
        agent = self.config_for("claude-code", task_name="20_enhanced_index_asof")
        self.assertEqual(
            agent.get("import_path"),
            "harbor_integration.coding_agent.claude_code:ClaudeCode",
        )
        self.assertEqual(agent["env"]["CLAUDE_CODE_SHELL_PREFIX"], "/isolation/shell_client.py")
        self.assertEqual(agent["env"]["CLAUDE_BASH_NO_LOGIN"], "1")


class AgentImportValidationTests(unittest.TestCase):
    def test_accepts_only_the_matching_local_adapter(self):
        for agent_name, import_path in (
            ("claude-code", "harbor_integration.coding_agent.claude_code:ClaudeCode"),
            ("codex", "harbor_integration.coding_agent.codex:Codex"),
        ):
            with self.subTest(agent_name=agent_name):
                self.assertEqual(_validate_agent_import(agent_name, import_path), import_path)

    def test_rejects_arbitrary_cross_agent_and_builtin_imports(self):
        invalid_routes = (
            ("claude-code", "untrusted.module:Agent"),
            ("codex", "untrusted.module:Agent"),
            ("claude-code", "harbor_integration.coding_agent.codex:Codex"),
            ("codex", "harbor_integration.coding_agent.claude_code:ClaudeCode"),
            ("claude-code", "harbor.agents.installed.claude_code:ClaudeCode"),
            ("codex", "harbor.agents.installed.codex:Codex"),
            ("claude-code", None),
            ("codex", None),
        )
        for agent_name, import_path in invalid_routes:
            with self.subTest(agent_name=agent_name, import_path=import_path):
                with self.assertRaises(RuntimeError):
                    _validate_agent_import(agent_name, import_path)


if __name__ == "__main__":
    unittest.main()
