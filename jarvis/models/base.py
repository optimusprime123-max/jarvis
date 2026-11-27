from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol

from jarvis.config import ProviderSettings


class ModelError(RuntimeError):
    """A provider request failed or returned an unusable response."""


@dataclass(frozen=True)
class ToolCall:
    id: str
    name: str
    arguments: dict[str, Any]


@dataclass(frozen=True)
class ModelRequest:
    """Provider-neutral request with an output ceiling for adapters that support it."""

    model: str
    messages: list[dict[str, Any]]
    tools: list[dict[str, Any]]
    max_output_tokens: int = 4_096

    def __post_init__(self) -> None:
        if isinstance(self.max_output_tokens, bool) or not isinstance(self.max_output_tokens, int) or self.max_output_tokens < 1:
            raise ValueError("max_output_tokens must be a positive integer.")


@dataclass(frozen=True)
class ModelResponse:
    text: str = ""
    tool_calls: list[ToolCall] = field(default_factory=list)
    usage: dict[str, int] = field(default_factory=dict)
    raw: dict[str, Any] = field(default_factory=dict, repr=False)


class ModelProvider(Protocol):
    def complete(self, request: ModelRequest) -> ModelResponse: ...


class ConfiguredProvider:
    def __init__(self, settings: ProviderSettings):
        self.settings = settings

    def complete(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError
