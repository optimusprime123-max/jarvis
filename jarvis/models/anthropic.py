from __future__ import annotations

from typing import Any

from jarvis.models.base import ConfiguredProvider, ModelError, ModelRequest, ModelResponse, ProviderCapabilities, ToolCall
from jarvis.models.http import api_key, post_json, usage_counts
from jarvis.models.images import message_images


class AnthropicProvider(ConfiguredProvider):
    capabilities = ProviderCapabilities(
        protocol="anthropic-messages",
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
        if not url.endswith("/v1/messages"):
            url += "/v1/messages"
        key = api_key(self.settings, required=self.settings.locality == "online")
        system, messages = _anthropic_messages(request.messages)
        configured_limit = int((self.settings.options or {}).get("max_tokens", request.max_output_tokens))
        body: dict[str, Any] = {
            "model": request.model,
            "max_tokens": min(request.max_output_tokens, configured_limit),
            "messages": messages,
        }
        if system:
            body["system"] = system
        if request.tools:
            body["tools"] = [
                {"name": item["function"]["name"], "description": item["function"].get("description", ""), "input_schema": item["function"].get("parameters", {"type": "object", "properties": {}})}
                for item in request.tools
            ]
        result = post_json(url, body, {"x-api-key": key, "anthropic-version": "2023-06-01"}, self.settings.timeout_seconds)
        text: list[str] = []
        calls: list[ToolCall] = []
        for item in result.get("content", []) or []:
            if item.get("type") == "text":
                text.append(str(item.get("text", "")))
            elif item.get("type") == "tool_use":
                arguments = item.get("input", {})
                if not isinstance(arguments, dict):
                    raise ModelError("Anthropic tool arguments must be a JSON object.")
                calls.append(ToolCall(str(item.get("id", "")), str(item.get("name", "")), arguments))
        return ModelResponse("\n".join(text), calls, usage_counts(result.get("usage"), "input_tokens", "output_tokens"), result)


def _anthropic_messages(source: list[dict[str, Any]]) -> tuple[str, list[dict[str, Any]]]:
    system: list[str] = []
    messages: list[dict[str, Any]] = []
    for message in source:
        role = message.get("role")
        if role == "system":
            system.append(str(message.get("content", "")))
        elif role == "tool":
            result = {"type": "tool_result", "tool_use_id": message.get("tool_call_id", ""), "content": str(message.get("content", ""))}
            if messages and messages[-1]["role"] == "user" and isinstance(messages[-1]["content"], list):
                messages[-1]["content"].append(result)
            else:
                messages.append({"role": "user", "content": [result]})
        elif role in {"user", "assistant"}:
            content: list[dict[str, Any]] = []
            body = message.get("content", "")
            if body:
                content.append({"type": "text", "text": str(body)})
            images = message_images(message)
            if role == "user":
                content.extend({
                    "type": "image",
                    "source": {"type": "base64", "media_type": image["mime_type"], "data": image["data"]},
                } for image in message_images(message))
            if role == "assistant":
                for call in message.get("tool_calls", []) or []:
                    arguments = call.get("function", {}).get("arguments", {})
                    if isinstance(arguments, str):
                        import json
                        try:
                            arguments = json.loads(arguments)
                        except json.JSONDecodeError:
                            arguments = {}
                    content.append({"type": "tool_use", "id": call.get("id", ""), "name": call.get("function", {}).get("name", ""), "input": arguments})
            if role == "user" and messages and messages[-1]["role"] == "user":
                previous = messages[-1]["content"]
                if not isinstance(previous, list):
                    previous = [{"type": "text", "text": str(previous)}] if previous else []
                    messages[-1]["content"] = previous
                previous.extend(content)
            else:
                messages.append({"role": role, "content": content or ""})
    return "\n\n".join(system), messages
