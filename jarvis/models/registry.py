from __future__ import annotations

from importlib.metadata import entry_points

from jarvis.config import ProviderSettings
from jarvis.models.base import ConfiguredProvider, ModelError, ModelProvider


def provider_names() -> list[str]:
    builtins = ["openai-chat", "openai-responses", "anthropic", "gemini", "ollama", "opencode"]
    try:
        discovered = sorted(item.name for item in entry_points(group="jarvis.model_adapters"))
    except TypeError:
        discovered = sorted(item.name for item in entry_points().get("jarvis.model_adapters", []))
    return sorted(set(builtins + discovered))


def create_provider(settings: ProviderSettings) -> ModelProvider:
    builtins = {
        "openai-chat": ("jarvis.models.openai", "OpenAIChatProvider"),
        "openai-compatible": ("jarvis.models.openai", "OpenAIChatProvider"),
        "openai-responses": ("jarvis.models.openai", "OpenAIResponsesProvider"),
        "anthropic": ("jarvis.models.anthropic", "AnthropicProvider"),
        "gemini": ("jarvis.models.gemini", "GeminiProvider"),
        "ollama": ("jarvis.models.ollama", "OllamaProvider"),
        "opencode": ("jarvis.models.opencode", "OpenCodeProvider"),
    }
    target = builtins.get(settings.adapter)
    if target:
        from importlib import import_module

        module = import_module(target[0])
        cls = getattr(module, target[1])
        return cls(settings)
    try:
        plugins = entry_points(group="jarvis.model_adapters")
        plugin = next((item for item in plugins if item.name == settings.adapter), None)
    except TypeError:
        plugin = next((item for item in entry_points().get("jarvis.model_adapters", []) if item.name == settings.adapter), None)
    if plugin is None:
        raise ModelError(f"Unknown model adapter {settings.adapter!r}. Built-ins: {', '.join(sorted(builtins))}. External adapters use the 'jarvis.model_adapters' entry-point group.")
    factory = plugin.load()
    instance = factory(settings)
    if not callable(getattr(instance, "complete", None)):
        raise ModelError(f"Adapter plugin {settings.adapter!r} must return an object with complete(request).")
    return instance
