from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Literal, Protocol

from jarvis.config import ProviderSettings


class ModelError(RuntimeError):
    """A provider request failed or returned an unusable response."""


ToolCallingMode = Literal["native", "prompted_json", "unsupported", "unknown"]


@dataclass(frozen=True)
class ProviderCapabilities:
    """Versioned adapter-level feature declaration, separate from model guarantees."""

    contract_version: int = 1
    protocol: str = "unknown"
    tool_calling_mode: ToolCallingMode = "unknown"
    image_input: bool | None = None
    output_token_limit: bool | None = None
    usage_reporting: bool | None = None
    streaming: bool | None = None
    request_cancellation: bool | None = None

    def __post_init__(self) -> None:
        if type(self.contract_version) is not int or self.contract_version < 1:
            raise ValueError("Provider capability contract_version must be a positive integer.")
        if (
            not isinstance(self.protocol, str)
            or not self.protocol
            or len(self.protocol) > 120
            or any(ord(character) < 32 or ord(character) == 127 for character in self.protocol)
        ):
            raise ValueError("Provider capability protocol must contain 1 to 120 characters.")
        if self.tool_calling_mode not in ("native", "prompted_json", "unsupported", "unknown"):
            raise ValueError("Provider tool_calling_mode must be native, prompted_json, unsupported, or unknown.")
        for name in ("image_input", "output_token_limit", "usage_reporting", "streaming", "request_cancellation"):
            value = getattr(self, name)
            if value is not None and type(value) is not bool:
                raise ValueError(f"Provider capability {name} must be true, false, or unknown.")


UNKNOWN_PROVIDER_CAPABILITIES = ProviderCapabilities()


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
    capabilities = UNKNOWN_PROVIDER_CAPABILITIES

    def __init__(self, settings: ProviderSettings):
        self.settings = settings

    def complete(self, request: ModelRequest) -> ModelResponse:
        raise NotImplementedError


def provider_capabilities(provider: ModelProvider) -> ProviderCapabilities:
    """Return declared adapter capabilities; legacy plugins remain explicitly unknown."""

    try:
        capabilities = getattr(provider, "capabilities", None)
    except Exception as exc:
        raise ModelError(f"Provider capability declaration could not be read: {type(exc).__name__}.") from exc
    if capabilities is None:
        return UNKNOWN_PROVIDER_CAPABILITIES
    if not isinstance(capabilities, ProviderCapabilities):
        raise ModelError("Provider capabilities must be a ProviderCapabilities instance.")
    if capabilities.contract_version > 1:
        raise ModelError(
            f"Provider capability contract version {capabilities.contract_version} is newer than Jarvis supports (1)."
        )
    return capabilities


def validate_provider_request(provider: ModelProvider, request: ModelRequest) -> ProviderCapabilities:
    """Reject features an adapter explicitly marks unsupported before reserving usage."""

    capabilities = provider_capabilities(provider)
    if request.tools and capabilities.tool_calling_mode == "unsupported":
        raise ModelError(
            f"Adapter protocol {capabilities.protocol} does not support Jarvis tool calls; no model request was sent."
        )
    if capabilities.image_input is False:
        from jarvis.models.images import message_images

        if any(message_images(message) for message in request.messages):
            raise ModelError(
                f"Adapter protocol {capabilities.protocol} cannot encode image input; no model request was sent."
            )
    return capabilities


def complete_provider(provider: ModelProvider, request: ModelRequest) -> ModelResponse:
    """Apply the provider contract at the runtime boundary and validate its normalized result."""

    validate_provider_request(provider, request)
    response = provider.complete(request)
    if not isinstance(response, ModelResponse):
        raise ModelError("Provider adapter complete(request) must return ModelResponse.")
    if not isinstance(response.text, str):
        raise ModelError("Provider ModelResponse.text must be text.")
    if not isinstance(response.tool_calls, list) or any(not isinstance(call, ToolCall) for call in response.tool_calls):
        raise ModelError("Provider ModelResponse.tool_calls must be a list of normalized ToolCall values.")
    if any(
        not isinstance(call.id, str)
        or not isinstance(call.name, str)
        or not call.name
        or not isinstance(call.arguments, dict)
        for call in response.tool_calls
    ):
        raise ModelError("Normalized ToolCall values require a text ID, non-empty name, and object arguments.")
    if not isinstance(response.usage, dict):
        raise ModelError("Provider ModelResponse.usage must be an object.")
    for name, count in response.usage.items():
        if not isinstance(name, str) or type(count) is not int or count < 0:
            raise ModelError("Provider usage counters must be non-negative integer values keyed by text names.")
    if not isinstance(response.raw, dict):
        raise ModelError("Provider ModelResponse.raw must be an object.")
    return response
