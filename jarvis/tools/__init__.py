"""Built-in Jarvis tools."""

from jarvis.tools.desktop import install_desktop_tools
from jarvis.tools.browser import install_browser_tools
from jarvis.tools.agents import install_agent_tools
from jarvis.tools.files import install_file_tools
from jarvis.tools.skills import install_skill_tools
from jarvis.tools.missions import install_mission_tools
from jarvis.tools.research import install_research_tools
from jarvis.tools.memory import install_memory_tools
from jarvis.tools.registry import Tool, ToolContext, ToolError, ToolRegistry
from jarvis.tools.system import install_system_tools
from jarvis.config import ProviderSettings
from jarvis.research import SearchBackend


def install_builtin_tools(
    registry: ToolRegistry,
    provider_settings: ProviderSettings | None = None,
    provider_profiles: dict[str, ProviderSettings] | None = None,
    default_provider_name: str | None = None,
    search_backend: SearchBackend | None = None,
) -> None:
    install_mission_tools(registry)
    install_file_tools(registry)
    install_skill_tools(registry)
    install_desktop_tools(registry)
    install_browser_tools(registry)
    install_research_tools(registry, search_backend)
    install_memory_tools(registry)
    install_system_tools(registry)
    if provider_settings:
        profiles = dict(provider_profiles or {})
        active_name = default_provider_name or "mission"
        profiles[active_name] = provider_settings
        install_agent_tools(registry, provider_settings, profiles, active_name)


__all__ = ["Tool", "ToolContext", "ToolError", "ToolRegistry", "install_builtin_tools", "install_file_tools"]
