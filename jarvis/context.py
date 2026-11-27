from __future__ import annotations

import json
from dataclasses import dataclass
from typing import Any

from jarvis.models.images import image_description, image_token_estimate, message_images


_TRUNCATION_MARKER = "\n[Earlier output truncated by Jarvis for context limits.]"
_MAX_NON_USER_CONTENT_BYTES = 32_000


class ContextBudgetError(ValueError):
    """The protected mission instructions and tool schemas cannot fit the provider budget."""


@dataclass(frozen=True)
class PreparedContext:
    messages: list[dict[str, Any]]
    estimated_input_tokens: int
    omitted_turns: int
    omitted_images: int = 0


class ContextWindowManager:
    """Build a bounded provider view without mutating the locally saved transcript.

    The estimate is tokenizer-independent so the same manager works with local
    models and providers that use different tokenizers. It is a planning estimate,
    not a substitute for configuring the model's actual context limit.
    """

    def __init__(self, context_window_tokens: int):
        if context_window_tokens < 4_096:
            raise ContextBudgetError("context_window_tokens must be at least 4096")
        self.context_window_tokens = context_window_tokens
        self.input_budget_tokens = context_window_tokens - min(
            8_192, max(1_024, context_window_tokens // 4)
        )
        self.output_budget_tokens = context_window_tokens - self.input_budget_tokens

    def prepare(
        self,
        messages: list[dict[str, Any]],
        tools: list[dict[str, Any]],
    ) -> PreparedContext:
        prefix, turns = _split_mission(messages)
        kept = list(turns)
        archived_user_messages: list[str] = []
        omitted_turns = 0
        omitted_images = 0
        content_byte_limit = _MAX_NON_USER_CONTENT_BYTES

        while True:
            provider_messages = [*_copy_and_bound(prefix, content_byte_limit)]
            if archived_user_messages or omitted_turns:
                note = _omission_note(archived_user_messages, omitted_turns, omitted_images)
                insert_at = 1 if provider_messages and provider_messages[0].get("role") == "system" else 0
                provider_messages.insert(insert_at, note)
            for turn in kept:
                provider_messages.extend(_copy_and_bound(turn, content_byte_limit))

            estimate = estimate_input_tokens(provider_messages, tools)
            if estimate <= self.input_budget_tokens:
                return PreparedContext(provider_messages, estimate, omitted_turns, omitted_images)

            # Keep the active/latest turn intact. If even it cannot fit with the
            # protected system prompt and mission goal, stop before contacting a model.
            if len(kept) <= 1 and content_byte_limit > 256:
                content_byte_limit = max(256, content_byte_limit // 2)
                continue
            if len(kept) <= 1:
                raise ContextBudgetError(
                    "The protected mission instructions, latest turn, and tool definitions "
                    f"need about {estimate:,} input tokens, above this provider's "
                    f"{self.input_budget_tokens:,}-token request budget. Increase "
                    "context_window_tokens or start a shorter mission."
                )

            removed = kept.pop(0)
            omitted_turns += 1
            omitted_images += sum(
                len(message.get("images", []))
                for message in removed
                if isinstance(message.get("images", []), list)
            )
            archived_user_messages.extend(
                _as_user_text(message.get("content"))
                for message in removed
                if message.get("role") == "user"
            )


def estimate_input_tokens(messages: list[dict[str, Any]], tools: list[dict[str, Any]]) -> int:
    encoder = json.JSONEncoder(ensure_ascii=False, separators=(",", ":"), default=str)
    image_tokens = 0
    bounded_messages = []
    for original in messages:
        message = dict(original)
        images = message.get("images", [])
        if isinstance(images, list) and images:
            validated_images = message_images(message)
            image_tokens += image_token_estimate(validated_images)
            message["images"] = [image_description(image) for image in validated_images]
        elif "images" in message:
            message_images(message)
        bounded_messages.append(message)
    encoded_bytes = sum(
        len(chunk.encode("utf-8"))
        for chunk in encoder.iterencode({"messages": bounded_messages, "tools": tools})
    )
    # Two bytes per estimated token gives a useful cross-provider planning bound;
    # the reserved reply headroom absorbs ordinary tokenizer variance.
    return max(1, (encoded_bytes + 1) // 2) + image_tokens


def _split_mission(messages: list[dict[str, Any]]) -> tuple[list[dict[str, Any]], list[list[dict[str, Any]]]]:
    """Keep the system prompt and initial goal fixed; group later exchanges by user turn."""
    prefix: list[dict[str, Any]] = []
    cursor = 0
    if messages and messages[0].get("role") == "system":
        prefix.append(messages[0])
        cursor = 1
    if cursor < len(messages) and messages[cursor].get("role") == "user":
        prefix.append(messages[cursor])
        cursor += 1

    turns: list[list[dict[str, Any]]] = []
    for message in messages[cursor:]:
        if message.get("role") == "user" or not turns:
            turns.append([])
        turns[-1].append(message)
    return prefix, turns


def _copy_and_bound(messages: list[dict[str, Any]], content_byte_limit: int) -> list[dict[str, Any]]:
    result: list[dict[str, Any]] = []
    for original in messages:
        message = dict(original)
        content = message.get("content")
        if message.get("role") in {"assistant", "tool"} and isinstance(content, str):
            encoded = content.encode("utf-8")
            if len(encoded) > content_byte_limit:
                shortened = encoded[:content_byte_limit].decode("utf-8", errors="ignore")
                message["content"] = shortened + _TRUNCATION_MARKER
        # Do not truncate tool-call arguments: that could turn valid JSON into a
        # different action. If they do not fit, the budget guard will pause safely.
        result.append(message)
    return result


def _omission_note(user_messages: list[str], omitted_turns: int, omitted_images: int = 0) -> dict[str, str]:
    content = (
        f"Jarvis omitted {omitted_turns} earlier conversation turn(s) from this provider request "
        "to stay within the configured context budget. Their assistant and tool outputs are not "
        "available in this request; the full transcript remains saved locally."
    )
    if omitted_images:
        content += f" {omitted_images} earlier image attachment(s) were also omitted from this provider request."
    if user_messages:
        content += "\n\nEarlier user follow-ups, preserved verbatim and in order:\n"
        for index, user_message in enumerate(user_messages, start=1):
            content += f"\n[{index}]\n{user_message}\n"
    return {"role": "user", "content": content}


def _as_user_text(content: Any) -> str:
    if isinstance(content, str):
        return content
    return json.dumps(content, ensure_ascii=False, separators=(",", ":"), default=str)
