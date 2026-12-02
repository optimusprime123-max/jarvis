from __future__ import annotations

from typing import Any
from urllib.parse import quote

from jarvis.models.base import ConfiguredProvider, ModelError, ModelRequest, ModelResponse, ProviderCapabilities, ToolCall
from jarvis.models.http import api_key, post_json, usage_counts
from jarvis.models.images import message_images


class GeminiProvider(ConfiguredProvider):
    capabilities = ProviderCapabilities(
        protocol="gemini-generate-content",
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
            raise ModelError("Set this provider's model in config.json.")
        key = api_key(self.settings, required=self.settings.locality == "online")
        base = self.settings.base_url
        suffix = f"/models/{quote(request.model, safe='')}:generateContent"
        url = base if base.endswith(":generateContent") else base + suffix
        body = _gemini_body(request)
        result = post_json(url, body, {"x-goog-api-key": key} if key else {}, self.settings.timeout_seconds)
        candidates = result.get("candidates", []) or []
        if not candidates:
            raise ModelError("Gemini response did not contain a candidate.")
        text: list[str] = []
        calls: list[ToolCall] = []
        for part in candidates[0].get("content", {}).get("parts", []) or []:
            if "text" in part:
                text.append(str(part["text"]))
            function = part.get("functionCall")
            if isinstance(function, dict):
                args = function.get("args", {})
                if not isinstance(args, dict):
                    raise ModelError("Gemini function arguments must be an object.")
                calls.append(ToolCall(str(function.get("id", "")), str(function.get("name", "")), args))
        usage = result.get("usageMetadata", {})
        return ModelResponse("\n".join(text), calls, usage_counts(usage, "promptTokenCount", "candidatesTokenCount"), result)


def _gemini_body(messages: list[dict[str, Any]] | ModelRequest) -> dict[str, Any]:
    request = messages if isinstance(messages, ModelRequest) else ModelRequest("", messages, [])
    system: list[str] = []
    contents: list[dict[str, Any]] = []
    for message in request.messages:
        role = message.get("role")
        if role == "system":
            system.append(str(message.get("content", "")))
        elif role == "tool":
            contents.append({"role": "user", "parts": [{"functionResponse": {"name": _tool_name_for_call(request.messages, message.get("tool_call_id", "")), "response": _safe_json(message.get("content", ""))}}]})
        elif role in {"user", "assistant"}:
            parts: list[dict[str, Any]] = []
            if message.get("content"):
                parts.append({"text": str(message["content"])})
            images = message_images(message)
            if role == "user":
                parts.extend({
                    "inlineData": {"mimeType": image["mime_type"], "data": image["data"]},
                } for image in images)
            if role == "assistant":
                for call in message.get("tool_calls", []) or []:
                    fn = call.get("function", {})
                    try:
                        args = fn.get("arguments", "{}")
                        if isinstance(args, str):
                            import json
                            args = json.loads(args)
                    except (ValueError, TypeError):
                        args = {}
                    parts.append({"functionCall": {"name": fn.get("name", ""), "args": args}})
            if parts:
                provider_role = "model" if role == "assistant" else "user"
                if provider_role == "user" and contents and contents[-1]["role"] == "user":
                    contents[-1]["parts"].extend(parts)
                else:
                    contents.append({"role": provider_role, "parts": parts})
    body: dict[str, Any] = {
        "contents": contents,
        "generationConfig": {"maxOutputTokens": request.max_output_tokens},
    }
    if system:
        body["systemInstruction"] = {"parts": [{"text": "\n\n".join(system)}]}
    if request.tools:
        body["tools"] = [{"functionDeclarations": [
            {"name": tool["function"]["name"], "description": tool["function"].get("description", ""), "parametersJsonSchema": tool["function"].get("parameters", {"type": "object", "properties": {}})}
            for tool in request.tools
        ]}]
    return body


def _tool_name_for_call(messages: list[dict[str, Any]], call_id: str) -> str:
    for message in reversed(messages):
        for call in message.get("tool_calls", []) or []:
            if call.get("id") == call_id:
                return str(call.get("function", {}).get("name", ""))
    return "unknown_tool"


def _safe_json(value: Any) -> Any:
    import json
    try:
        return json.loads(value) if isinstance(value, str) else value
    except (ValueError, TypeError):
        return {"result": str(value)}
