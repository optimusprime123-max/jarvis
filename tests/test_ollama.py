from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

from jarvis.config import ProviderSettings, initialize_config, load_settings
from jarvis.models.base import ModelError, ModelRequest
from jarvis.models.ollama import OllamaProvider, _chat_url, _ollama_messages
from jarvis.models.registry import create_provider, provider_names


class OllamaAdapterTests(unittest.TestCase):
    def test_native_ollama_request_enforces_context_and_output_limits(self) -> None:
        settings = ProviderSettings(
            "ollama", "local", "http://127.0.0.1:11434", "qwen3.5:9b", "", 5,
            options={"temperature": 0.2}, context_window_tokens=8192,
        )
        request = ModelRequest(
            "qwen3.5:9b",
            [{"role": "user", "content": "Call smoke.confirm."}],
            [{"type": "function", "function": {"name": "smoke.confirm", "parameters": {"type": "object"}}}],
            max_output_tokens=321,
        )
        raw = {
            "message": {"role": "assistant", "content": "Verified.", "tool_calls": [{
                "function": {"name": "smoke.confirm", "arguments": {"value": "jarvis-local-ok"}},
            }]},
            "prompt_eval_count": 20,
            "eval_count": 4,
        }
        with patch("jarvis.models.ollama.post_json", return_value=raw) as post:
            response = OllamaProvider(settings).complete(request)

        self.assertEqual(post.call_args.args[0], "http://127.0.0.1:11434/api/chat")
        body = post.call_args.args[1]
        self.assertEqual(body["options"], {"temperature": 0.2, "num_ctx": 8192, "num_predict": 321})
        self.assertEqual(body["tools"], request.tools)
        self.assertFalse(body["stream"])
        self.assertEqual(response.text, "Verified.")
        self.assertEqual(response.tool_calls[0].name, "smoke.confirm")
        self.assertEqual(response.tool_calls[0].arguments, {"value": "jarvis-local-ok"})
        self.assertEqual(response.usage, {"input_tokens": 20, "output_tokens": 4})

    def test_native_message_mapping_preserves_tool_history_and_images(self) -> None:
        image = {"mime_type": "image/jpeg", "data": "aGVsbG8=", "width": 4, "height": 3}
        source = [
            {"role": "system", "content": "Follow the task."},
            {"role": "user", "content": "Inspect this.", "images": [image]},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call-1", "function": {"name": "files.search", "arguments": "{\"query\":\"notes\"}"},
            }]},
            {"role": "tool", "tool_call_id": "call-1", "name": "files.search", "content": "{\"count\":1}"},
        ]

        mapped = _ollama_messages(source)

        self.assertEqual(mapped[1]["images"], ["aGVsbG8="])
        self.assertEqual(mapped[2]["tool_calls"][0]["function"]["arguments"], {"query": "notes"})
        self.assertEqual(mapped[3]["tool_name"], "files.search")
        self.assertEqual(mapped[3]["tool_call_id"], "call-1")

    def test_reserved_context_and_output_options_cannot_override_jarvis_budgets(self) -> None:
        for key in ("num_ctx", "num_predict"):
            settings = ProviderSettings(
                "ollama", "local", "http://127.0.0.1:11434", "qwen3", "", 5,
                options={key: 262144}, context_window_tokens=8192,
            )
            with self.subTest(key=key), self.assertRaisesRegex(ModelError, "Jarvis context and output limits"):
                OllamaProvider(settings).complete(ModelRequest("qwen3", [{"role": "user", "content": "Hi"}], []))

    def test_native_response_rejects_malformed_tool_arguments(self) -> None:
        settings = ProviderSettings("ollama", "local", "http://127.0.0.1:11434", "qwen3", "", 5)
        request = ModelRequest("qwen3", [{"role": "user", "content": "Hi"}], [])
        raw = {"message": {"role": "assistant", "tool_calls": [{
            "function": {"name": "files.search", "arguments": "not-json"},
        }]}}
        with patch("jarvis.models.ollama.post_json", return_value=raw):
            with self.assertRaisesRegex(ModelError, "invalid JSON tool arguments"):
                OllamaProvider(settings).complete(request)

    def test_adapter_registration_and_endpoint_normalization(self) -> None:
        settings = ProviderSettings("ollama", "local", "http://127.0.0.1:11434/api/", "qwen3", "")
        self.assertIsInstance(create_provider(settings), OllamaProvider)
        self.assertIn("ollama", provider_names())
        self.assertEqual(_chat_url("http://127.0.0.1:11434"), "http://127.0.0.1:11434/api/chat")
        self.assertEqual(_chat_url("http://127.0.0.1:11434/api"), "http://127.0.0.1:11434/api/chat")
        self.assertEqual(_chat_url("http://127.0.0.1:11434/api/chat"), "http://127.0.0.1:11434/api/chat")

    def test_fresh_config_defaults_to_native_loopback_ollama(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = initialize_config(Path(temporary) / "data")
            settings = load_settings(config)
        local = settings.providers["local"]
        self.assertEqual(local.adapter, "ollama")
        self.assertEqual(local.base_url, "http://127.0.0.1:11434")
        self.assertEqual(local.locality, "local")
        self.assertEqual(local.context_window_tokens, 8_192)


if __name__ == "__main__":
    unittest.main()
