from __future__ import annotations

import json
from typing import Any

from jarvis.models.base import ConfiguredProvider, ModelError, ModelRequest, ModelResponse, ProviderCapabilities, ToolCall
from jarvis.models.http import api_key, post_json, usage_counts
from jarvis.models.images import message_images


class OpenAIChatProvider(ConfiguredProvider):
    """OpenAI Chat Completions protocol; also covers compatible local servers and gateways."""

    capabilities = ProviderCapabilities(
        protocol="openai-chat-completions",
        tool_calling_mode="native",
        image_input=True,
        output_token_limit=True,
        usage_reporting=True,
        streaming=False,
        request_cancellation=False,
    )

    def complete(self, request: ModelRequest) -> ModelResponse:
        if not self.settings.base_url:
            raise ModelError("Set this provider's base_url in config.json.")
        if not request.model:
            raise ModelError("Set this provider's model in config.json or pass --model.")
        url = self.settings.base_url
        if not url.endswith("/chat/completions"):
            url += "/chat/completions"
        key = api_key(self.settings, required=self.settings.locality == "online")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        options = self.settings.options or {}
        token_field = str(options.get("max_tokens_field", "max_tokens"))
        if token_field not in {"max_tokens", "max_completion_tokens"}:
            raise ModelError("OpenAI Chat max_tokens_field must be 'max_tokens' or 'max_completion_tokens'.")
        body: dict[str, Any] = {"model": request.model, "messages": _chat_messages(request.messages)}
        body[token_field] = request.max_output_tokens
        if request.tools:
            body["tools"] = request.tools
            body["tool_choice"] = "auto"
        result = post_json(url, body, headers, self.settings.timeout_seconds)
        choices = result.get("choices")
        if not isinstance(choices, list) or not choices:
            raise ModelError("Chat Completions response did not contain a choice.")
        message = choices[0].get("message", {})
        text = _text_content(message.get("content"))
        calls: list[ToolCall] = []
        for item in message.get("tool_calls", []) or []:
            function = item.get("function", {})
            try:
                arguments = json.loads(function.get("arguments", "{}"))
            except (TypeError, json.JSONDecodeError) as exc:
                raise ModelError(f"Model returned invalid JSON arguments for {function.get('name', 'tool')}.") from exc
            if not isinstance(arguments, dict):
                raise ModelError("Model tool arguments must be a JSON object.")
            calls.append(ToolCall(str(item.get("id", "")), str(function.get("name", "")), arguments))
        return ModelResponse(text, calls, usage_counts(result.get("usage"), "prompt_tokens", "completion_tokens"), result)


class OpenAIResponsesProvider(ConfiguredProvider):
    capabilities = ProviderCapabilities(
        protocol="openai-responses",
        tool_calling_mode="native",
        image_input=True,
        output_token_limit=True,
        usage_reporting=True,
        streaming=False,
        request_cancellation=False,
    )

    def complete(self, request: ModelRequest) -> ModelResponse:
        if not self.settings.base_url:
            raise ModelError("Set this provider's base_url in config.json.")
        if not request.model:
            raise ModelError("Set this provider's model in config.json or pass --model.")
        url = self.settings.base_url
        if not url.endswith("/responses"):
            url += "/responses"
        key = api_key(self.settings, required=self.settings.locality == "online")
        headers = {"Authorization": f"Bearer {key}"} if key else {}
        instructions, input_items = _responses_input(request.messages)
        body: dict[str, Any] = {
            "model": request.model,
            "input": input_items,
            "max_output_tokens": request.max_output_tokens,
        }
        if instructions:
            body["instructions"] = instructions
        if request.tools:
            body["tools"] = [
                {
                    "type": "function",
                    "name": item["function"]["name"],
                    "description": item["function"].get("description", ""),
                    "parameters": item["function"].get("parameters", {"type": "object", "properties": {}}),
                    "strict": False,
                }
                for item in request.tools
            ]
            body["tool_choice"] = "auto"
        result = post_json(url, body, headers, self.settings.timeout_seconds)
        text_parts: list[str] = []
        calls: list[ToolCall] = []
        for item in result.get("output", []) or []:
            if item.get("type") == "message":
                for content in item.get("content", []) or []:
                    if content.get("type") in {"output_text", "text"}:
                        text_parts.append(str(content.get("text", "")))
            elif item.get("type") == "function_call":
                try:
                    arguments = json.loads(item.get("arguments", "{}"))
                except (TypeError, json.JSONDecodeError) as exc:
                    raise ModelError(f"Model returned invalid JSON arguments for {item.get('name', 'tool')}.") from exc
                if not isinstance(arguments, dict):
                    raise ModelError("Model tool arguments must be a JSON object.")
                calls.append(ToolCall(str(item.get("call_id", item.get("id", ""))), str(item.get("name", "")), arguments))
        return ModelResponse("\n".join(text_parts), calls, usage_counts(result.get("usage"), "input_tokens", "output_tokens"), result)


def _responses_input(messages: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    instructions: list[str] = []
    items: list[dict[str, Any]] = []
    for message in messages:
        role = message.get("role")
        if role == "system":
            instructions.append(str(message.get("content", "")))
        elif role == "tool":
            items.append({"type": "function_call_output", "call_id": message.get("tool_call_id", ""), "output": str(message.get("content", ""))})
        elif role in {"user", "assistant"}:
            content = message.get("content", "")
            images = message_images(message)
            parts: list[dict[str, Any]] = []
            if content:
                parts.append({"type": "input_text", "text": _text_content(content)})
            if images:
                parts.extend({
                    "type": "input_image",
                    "image_url": f"data:{image['mime_type']};base64,{image['data']}",
                    "detail": "auto",
                } for image in images)
            if parts:
                items.append({"role": role, "content": parts if images else _text_content(content)})
            if role == "assistant":
                for call in message.get("tool_calls", []) or []:
                    fn = call.get("function", {})
                    items.append({"type": "function_call", "call_id": call.get("id", ""), "name": fn.get("name", ""), "arguments": fn.get("arguments", "{}")})
    return "\n\n".join(part for part in instructions if part), items


def _text_content(content: Any) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        return "".join(str(part.get("text", "")) for part in content if isinstance(part, dict) and part.get("type") in {"text", "output_text"})
    return ""


def _chat_messages(source: list[dict[str, Any]]) -> list[dict[str, Any]]:
    messages: list[dict[str, Any]] = []
    for original in source:
        message = dict(original)
        images = message_images(message)
        message.pop("images", None)
        if images:
            parts: list[dict[str, Any]] = []
            if message.get("content"):
                parts.append({"type": "text", "text": _text_content(message["content"])})
            parts.extend({
                "type": "image_url",
                "image_url": {"url": f"data:{image['mime_type']};base64,{image['data']}", "detail": "auto"},
            } for image in images)
            message["content"] = parts
        messages.append(message)
    return messages
