from __future__ import annotations

import json
from typing import Any

from jarvis.models.base import ConfiguredProvider, ModelError, ModelRequest, ModelResponse, ProviderCapabilities, ToolCall
from jarvis.models.http import api_key, post_json, usage_counts
from jarvis.models.images import message_images


_RESERVED_OPTIONS = {"num_ctx", "num_predict"}


class OllamaProvider(ConfiguredProvider):
    """Native Ollama chat adapter with Jarvis-enforced context and output ceilings."""

    capabilities = ProviderCapabilities(
        protocol="ollama-native-chat",
        tool_calling_mode="native",
        image_input=True,
        output_token_limit=True,
        usage_reporting=True,
        streaming=False,
        request_cancellation=False,
    )

    def complete(self, request: ModelRequest) -> ModelResponse:
        if not self.settings.base_url:
            raise ModelError("Set this Ollama provider's base_url in config.json.")
        if not request.model:
            raise ModelError("Set this Ollama provider's model in config.json or pass --model.")
        configured_options = dict(self.settings.options or {})
        overridden = _RESERVED_OPTIONS.intersection(configured_options)
        if overridden:
            names = ", ".join(sorted(overridden))
            raise ModelError(f"Configure {names} through Jarvis context and output limits, not Ollama options.")

        options = {
            **configured_options,
            "num_ctx": self.settings.context_window_tokens,
            "num_predict": request.max_output_tokens,
        }
        body: dict[str, Any] = {
            "model": request.model,
            "messages": _ollama_messages(request.messages),
            "stream": False,
            "options": options,
        }
        if request.tools:
            body["tools"] = request.tools
        key = api_key(self.settings, required=self.settings.locality == "online")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        result = post_json(_chat_url(self.settings.base_url), body, headers, self.settings.timeout_seconds)
        message = result.get("message")
        if not isinstance(message, dict):
            raise ModelError("Ollama response did not contain a message object.")

        calls: list[ToolCall] = []
        for item in message.get("tool_calls", []) or []:
            if not isinstance(item, dict):
                raise ModelError("Ollama tool calls must be objects.")
            function = item.get("function", {})
            if not isinstance(function, dict):
                raise ModelError("Ollama tool call function must be an object.")
            arguments = function.get("arguments", {})
            if isinstance(arguments, str):
                try:
                    arguments = json.loads(arguments)
                except json.JSONDecodeError as exc:
                    raise ModelError("Ollama returned invalid JSON tool arguments.") from exc
            if not isinstance(arguments, dict):
                raise ModelError("Ollama tool arguments must be a JSON object.")
            calls.append(ToolCall(
                str(item.get("id", "")),
                str(function.get("name", "")),
                arguments,
            ))

        content = message.get("content", "")
        if content is None:
            content = ""
        if not isinstance(content, str):
            raise ModelError("Ollama response content must be text.")
        return ModelResponse(
            content,
            calls,
            usage_counts(result, "prompt_eval_count", "eval_count"),
            result,
        )


def _chat_url(base_url: str) -> str:
    base = base_url.rstrip("/")
    if base.endswith("/api/chat"):
        return base
    if base.endswith("/api"):
        return f"{base}/chat"
    return f"{base}/api/chat"


def _ollama_messages(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for message in source:
        role = message.get("role")
        if role not in {"system", "user", "assistant", "tool"}:
            raise ModelError(f"Ollama does not support message role {role!r}.")
        content = message.get("content")
        result: dict[str, Any] = {
            "role": role,
            "content": "" if content is None else str(content),
        }
        images = message_images(message)
        if images:
            result["images"] = [image["data"] for image in images]
        if role == "tool":
            name = message.get("name")
            if name:
                result["tool_name"] = str(name)
            call_id = message.get("tool_call_id")
            if call_id:
                result["tool_call_id"] = str(call_id)
        if role == "assistant":
            calls: list[dict[str, Any]] = []
            for call in message.get("tool_calls", []) or []:
                if not isinstance(call, dict):
                    raise ModelError("Saved tool calls must be objects.")
                function = call.get("function", {})
                if not isinstance(function, dict):
                    raise ModelError("Saved tool-call functions must be objects.")
                arguments = function.get("arguments", {})
                if isinstance(arguments, str):
                    try:
                        arguments = json.loads(arguments)
                    except json.JSONDecodeError as exc:
                        raise ModelError("Saved tool-call arguments contain invalid JSON.") from exc
                if not isinstance(arguments, dict):
                    raise ModelError("Saved tool-call arguments must be a JSON object.")
                item: dict[str, Any] = {
                    "function": {
                        "name": str(function.get("name", "")),
                        "arguments": arguments,
                    }
                }
                if call.get("id"):
                    item["id"] = str(call["id"])
                calls.append(item)
            if calls:
                result["tool_calls"] = calls
        messages.append(result)
    return messages
