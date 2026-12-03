from __future__ import annotations

import json
import os
import re
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any


CONFIG_SCHEMA_VERSION = 6
DEFAULT_CONTEXT_WINDOW_TOKENS = 32_768
MIN_CONTEXT_WINDOW_TOKENS = 4_096
MAX_CONTEXT_WINDOW_TOKENS = 2_000_000
DEFAULT_MAX_TOOL_ROUNDS = 40
DEFAULT_MAX_MISSION_MODEL_TOKENS = 300_000
DEFAULT_MAX_MISSION_MODEL_REQUESTS = 96
DEFAULT_MAX_MODEL_OUTPUT_TOKENS = 4_096


class ConfigError(ValueError):
    pass


def default_data_dir() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR")
    if override:
        return Path(override).expanduser().resolve()
    if os.name == "nt":
        local_app_data = os.environ.get("LOCALAPPDATA")
        if local_app_data:
            return Path(local_app_data) / "Jarvis"
    xdg_data = os.environ.get("XDG_DATA_HOME")
    if xdg_data:
        return Path(xdg_data) / "jarvis"
    return Path.home() / ".local" / "share" / "jarvis"


def default_roots() -> list[Path]:
    home = Path.home()
    candidates = [home / name for name in ("Documents", "Desktop", "Downloads")]
    return [path.resolve() for path in candidates if path.is_dir()]


@dataclass(frozen=True)
class ProviderSettings:
    adapter: str
    locality: str
    base_url: str
    model: str
    api_key_env: str
    timeout_seconds: int = 90
    options: dict[str, Any] | None = None
    context_window_tokens: int = DEFAULT_CONTEXT_WINDOW_TOKENS


@dataclass(frozen=True)
class Settings:
    data_dir: Path
    config_file: Path
    allowed_roots: tuple[Path, ...]
    skills_roots: tuple[Path, ...]
    excluded_directories: tuple[str, ...]
    max_index_file_bytes: int
    max_read_bytes: int
    max_tool_rounds: int
    providers: dict[str, ProviderSettings]
    default_provider: str
    max_mission_model_tokens: int = DEFAULT_MAX_MISSION_MODEL_TOKENS
    max_mission_model_requests: int = DEFAULT_MAX_MISSION_MODEL_REQUESTS
    max_model_output_tokens: int = DEFAULT_MAX_MODEL_OUTPUT_TOKENS
    search_adapter: str = "duckduckgo-html"
    search_base_url: str = ""

    @property
    def config_path(self) -> Path:
        return self.config_file

    @property
    def database_path(self) -> Path:
        return self.data_dir / "jarvis.sqlite3"


DEFAULT_EXCLUDES = (
    "$recycle.bin",
    "system volume information",
    "windows",
    "program files",
    "program files (x86)",
    "programdata",
    "appdata",
    "node_modules",
    ".git",
    ".venv",
    "venv",
    "__pycache__",
    "site-packages",
)


def _default_document(data_dir: Path) -> dict[str, Any]:
    skill_roots = [data_dir / "skills"]
    bundled_skills = Path(__file__).parent / "skills"
    if bundled_skills.is_dir():
        skill_roots.append(bundled_skills)
    codex_skills = Path.home() / ".codex" / "skills"
    if codex_skills.is_dir():
        skill_roots.append(codex_skills)
    document = {
        "config_version": CONFIG_SCHEMA_VERSION,
        "data_dir": str(data_dir),
        "allowed_roots": [str(path) for path in default_roots()],
        "skills_roots": [str(path) for path in skill_roots],
        "excluded_directories": list(DEFAULT_EXCLUDES),
        "max_index_file_bytes": 2_000_000,
        "max_read_bytes": 1_000_000,
        "max_tool_rounds": DEFAULT_MAX_TOOL_ROUNDS,
        "max_mission_model_tokens": DEFAULT_MAX_MISSION_MODEL_TOKENS,
        "max_mission_model_requests": DEFAULT_MAX_MISSION_MODEL_REQUESTS,
        "max_model_output_tokens": DEFAULT_MAX_MODEL_OUTPUT_TOKENS,
        "search": {"adapter": "duckduckgo-html", "base_url": ""},
        "default_provider": "local",
        "providers": {
            "local": {
                "adapter": "ollama",
                "locality": "local",
                "base_url": "http://127.0.0.1:11434",
                "model": "",
                "api_key_env": "",
                "timeout_seconds": 90,
                "context_window_tokens": 8_192,
            },
            "openai": {
                "adapter": "openai-responses",
                "locality": "online",
                "base_url": "https://api.openai.com/v1",
                "model": "",
                "api_key_env": "OPENAI_API_KEY",
                "timeout_seconds": 90,
            },
            "anthropic": {
                "adapter": "anthropic",
                "locality": "online",
                "base_url": "https://api.anthropic.com",
                "model": "",
                "api_key_env": "ANTHROPIC_API_KEY",
                "timeout_seconds": 90,
            },
            "claude": {
                "adapter": "anthropic",
                "locality": "online",
                "base_url": "https://api.anthropic.com",
                "model": "",
                "api_key_env": "ANTHROPIC_API_KEY",
                "timeout_seconds": 90,
            },
            "gemini": {
                "adapter": "gemini",
                "locality": "online",
                "base_url": "https://generativelanguage.googleapis.com/v1beta",
                "model": "",
                "api_key_env": "GEMINI_API_KEY",
                "timeout_seconds": 90,
            },
            "kimi": {
                "adapter": "openai-chat",
                "locality": "online",
                "base_url": "https://api.moonshot.ai/v1",
                "model": "",
                "api_key_env": "MOONSHOT_API_KEY",
                "timeout_seconds": 90,
            },
            "deepseek": {
                "adapter": "openai-chat",
                "locality": "online",
                "base_url": "https://api.deepseek.com",
                "model": "",
                "api_key_env": "DEEPSEEK_API_KEY",
                "timeout_seconds": 90,
            },
            "openrouter": {
                "adapter": "openai-chat",
                "locality": "online",
                "base_url": "https://openrouter.ai/api/v1",
                "model": "",
                "api_key_env": "OPENROUTER_API_KEY",
                "timeout_seconds": 120,
            },
            "opencode": {
                "adapter": "opencode",
                "locality": "online",
                "base_url": "http://127.0.0.1:4096",
                "model": "",
                "api_key_env": "",
                "timeout_seconds": 120,
            },
            "compatible": {
                "adapter": "openai-chat",
                "locality": "online",
                "base_url": "",
                "model": "",
                "api_key_env": "JARVIS_API_KEY",
                "timeout_seconds": 90,
            },
        },
    }
    for provider in document["providers"].values():
        provider.setdefault("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)
    return document


def initialize_config(data_dir: Path | None = None) -> Path:
    target = (data_dir or default_data_dir()).expanduser().resolve()
    target.mkdir(parents=True, exist_ok=True)
    (target / "skills").mkdir(exist_ok=True)
    config_path = target / "config.json"
    if not config_path.exists():
        _write_config_atomically(config_path, _default_document(target))
    return config_path


def load_settings(config_path: Path | None = None) -> Settings:
    if config_path is None:
        expected = default_data_dir() / "config.json"
    else:
        expected = config_path.expanduser().resolve()
    if not expected.is_file():
        raise ConfigError(f"Jarvis is not initialized. Run `jarvis init` first (expected {expected}).")

    try:
        raw = json.loads(expected.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise ConfigError(f"Could not read {expected}: {exc}") from exc
    if not isinstance(raw, dict):
        raise ConfigError("Jarvis config must contain a JSON object.")
    raw, needs_upgrade = _migrate_config_document(raw)

    data_dir = Path(raw.get("data_dir", expected.parent)).expanduser().resolve()
    root_values = raw.get("allowed_roots", [])
    if not isinstance(root_values, list):
        raise ConfigError("allowed_roots must be a list of absolute paths.")
    roots: list[Path] = []
    for value in root_values:
        root = Path(value).expanduser()
        if not root.is_absolute():
            raise ConfigError(f"Allowed roots must be absolute paths: {value!r}")
        roots.append(root.resolve())
    skill_roots: list[Path] = []
    default_skill_roots = [str(data_dir / "skills"), str(Path(__file__).parent / "skills")]
    skill_values = raw.get("skills_roots", default_skill_roots)
    if not isinstance(skill_values, list):
        raise ConfigError("skills_roots must be a list of absolute paths.")
    for value in skill_values:
        root = Path(value).expanduser()
        if root.is_absolute():
            skill_roots.append(root.resolve())

    provider_values = raw.get("providers", {})
    if not isinstance(provider_values, dict):
        raise ConfigError("providers must be a JSON object keyed by profile name.")
    providers: dict[str, ProviderSettings] = {}
    for name, value in provider_values.items():
        if not isinstance(name, str) or not isinstance(value, dict):
            continue
        adapter = str(value.get("adapter", "openai-chat")).strip()
        locality = str(value.get("locality", "online")).strip().lower()
        api_key_env = str(value.get("api_key_env", "")).strip()
        if api_key_env and not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]{0,127}", api_key_env):
            raise ConfigError(f"Provider {name!r} api_key_env must be a valid environment variable name.")
        if locality not in {"local", "online"}:
            raise ConfigError(f"Provider {name!r} locality must be 'local' or 'online'.")
        providers[name] = ProviderSettings(
            adapter=adapter,
            locality=locality,
            base_url=str(value.get("base_url", "")).rstrip("/"),
            model=str(value.get("model", "")).strip(),
            api_key_env=api_key_env,
            timeout_seconds=max(5, min(int(value.get("timeout_seconds", 90)), 600)),
            options=value.get("options") if isinstance(value.get("options"), dict) else {},
            context_window_tokens=_context_window_tokens(name, value.get("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)),
        )
        _validate_provider_endpoint(name, locality, providers[name].base_url)
    if not providers:
        raise ConfigError("No providers are configured. Add at least one provider in config.json.")
    default_provider = str(raw.get("default_provider", "local"))
    if default_provider not in providers:
        raise ConfigError(f"Default provider {default_provider!r} is not configured.")

    search_value = raw.get("search", {})
    if not isinstance(search_value, dict):
        raise ConfigError("search must be an object with adapter and base_url settings.")
    search_adapter = str(search_value.get("adapter", "duckduckgo-html")).strip().casefold()
    search_base_url = str(search_value.get("base_url", "")).strip()
    if search_adapter == "duckduckgo-html":
        if search_base_url:
            raise ConfigError("DuckDuckGo search does not accept a configured base_url.")
    elif search_adapter == "searxng-json":
        from jarvis.research import ResearchError, normalize_searxng_base_url

        try:
            search_base_url = normalize_searxng_base_url(search_base_url)
        except ResearchError as exc:
            raise ConfigError(f"Invalid SearXNG search endpoint: {exc}") from exc
    else:
        raise ConfigError("search.adapter must be 'duckduckgo-html' or 'searxng-json'.")

    max_index = max(1_024, min(int(raw.get("max_index_file_bytes", 2_000_000)), 64_000_000))
    max_read = max(1_024, min(int(raw.get("max_read_bytes", 1_000_000)), 16_000_000))
    max_rounds = max(1, min(int(raw.get("max_tool_rounds", DEFAULT_MAX_TOOL_ROUNDS)), 64))
    max_mission_tokens = _bounded_int(
        raw.get("max_mission_model_tokens", DEFAULT_MAX_MISSION_MODEL_TOKENS),
        "max_mission_model_tokens",
        4_096,
        1_000_000_000,
    )
    max_mission_requests = _bounded_int(
        raw.get("max_mission_model_requests", DEFAULT_MAX_MISSION_MODEL_REQUESTS),
        "max_mission_model_requests",
        1,
        10_000,
    )
    max_output_tokens = _bounded_int(
        raw.get("max_model_output_tokens", DEFAULT_MAX_MODEL_OUTPUT_TOKENS),
        "max_model_output_tokens",
        16,
        MAX_CONTEXT_WINDOW_TOKENS,
    )
    excludes_value = raw.get("excluded_directories", DEFAULT_EXCLUDES)
    if not isinstance(excludes_value, list):
        raise ConfigError("excluded_directories must be a list of directory names.")
    excludes = tuple(str(item).casefold() for item in excludes_value if str(item))
    if any("/" in item or "\\" in item for item in excludes):
        raise ConfigError("Excluded directory entries must be names, not paths.")
    settings = Settings(
        data_dir=data_dir,
        config_file=expected,
        allowed_roots=tuple(_unique_paths(roots)),
        skills_roots=tuple(_unique_paths(skill_roots)),
        excluded_directories=excludes,
        max_index_file_bytes=max_index,
        max_read_bytes=max_read,
        max_tool_rounds=max_rounds,
        providers=providers,
        default_provider=default_provider,
        max_mission_model_tokens=max_mission_tokens,
        max_mission_model_requests=max_mission_requests,
        max_model_output_tokens=max_output_tokens,
        search_adapter=search_adapter,
        search_base_url=search_base_url,
    )
    if needs_upgrade:
        try:
            _write_config_atomically(expected, raw)
        except OSError as exc:
            raise ConfigError(f"Could not persist the upgraded config at {expected}: {exc}") from exc
    return settings


def save_allowed_roots(settings: Settings, roots: list[Path]) -> None:
    raw = json.loads(settings.config_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ConfigError("Jarvis config must contain a JSON object.")
    raw, _needs_upgrade = _migrate_config_document(raw)
    raw["allowed_roots"] = [str(path.resolve()) for path in _unique_paths(roots)]
    _write_config_atomically(settings.config_path, raw)


def _migrate_config_document(raw: dict[str, Any]) -> tuple[dict[str, Any], bool]:
    version = raw.get("config_version", 0)
    if isinstance(version, bool) or not isinstance(version, int) or version < 0:
        raise ConfigError("config_version must be a non-negative integer.")
    if version > CONFIG_SCHEMA_VERSION:
        raise ConfigError(
            f"Config schema version {version} is newer than this Jarvis runtime supports ({CONFIG_SCHEMA_VERSION})."
        )
    document = dict(raw)
    changed = False
    while version < CONFIG_SCHEMA_VERSION:
        if version == 0:
            # Existing unversioned configs already use this shape; stamp them as v1.
            document["config_version"] = 1
            version = 1
            changed = True
        elif version == 1:
            # Give the Anthropic adapter a user-facing Claude profile without replacing custom profiles.
            providers = document.get("providers")
            if isinstance(providers, dict) and "claude" not in providers:
                anthropic = providers.get("anthropic")
                if isinstance(anthropic, dict):
                    migrated_providers = dict(providers)
                    migrated_providers["claude"] = dict(anthropic)
                    document["providers"] = migrated_providers
            document["config_version"] = 2
            version = 2
            changed = True
        elif version == 2:
            # Add a conservative per-profile context ceiling without changing model IDs.
            providers = document.get("providers")
            if isinstance(providers, dict):
                for provider in providers.values():
                    if isinstance(provider, dict):
                        provider.setdefault("context_window_tokens", DEFAULT_CONTEXT_WINDOW_TOKENS)
            document["config_version"] = 3
            version = 3
            changed = True
        elif version == 3:
            document.setdefault("max_mission_model_tokens", DEFAULT_MAX_MISSION_MODEL_TOKENS)
            document.setdefault("max_mission_model_requests", DEFAULT_MAX_MISSION_MODEL_REQUESTS)
            document.setdefault("max_model_output_tokens", DEFAULT_MAX_MODEL_OUTPUT_TOKENS)
            document["config_version"] = 4
            version = 4
            changed = True
        elif version == 4:
            document.setdefault("search", {"adapter": "duckduckgo-html", "base_url": ""})
            document["config_version"] = 5
            version = 5
            changed = True
        elif version == 5:
            # Raise the prior shipped default without changing user-selected round budgets.
            if document.get("max_tool_rounds") == 12:
                document["max_tool_rounds"] = DEFAULT_MAX_TOOL_ROUNDS
            document["config_version"] = 6
            version = 6
            changed = True
        else:  # pragma: no cover - protects future version additions
            raise ConfigError(f"No config migration is available from version {version}.")
    return document, changed


def _context_window_tokens(name: str, value: Any) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"Provider {name!r} context_window_tokens must be an integer.")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        raise ConfigError(f"Provider {name!r} context_window_tokens must be an integer.")
    if not MIN_CONTEXT_WINDOW_TOKENS <= parsed <= MAX_CONTEXT_WINDOW_TOKENS:
        raise ConfigError(
            f"Provider {name!r} context_window_tokens must be between "
            f"{MIN_CONTEXT_WINDOW_TOKENS} and {MAX_CONTEXT_WINDOW_TOKENS}."
        )
    return parsed


def _bounded_int(value: Any, name: str, minimum: int, maximum: int) -> int:
    if isinstance(value, bool):
        raise ConfigError(f"{name} must be an integer.")
    if isinstance(value, int):
        parsed = value
    elif isinstance(value, str) and value.strip().isdigit():
        parsed = int(value.strip())
    else:
        raise ConfigError(f"{name} must be an integer.")
    if not minimum <= parsed <= maximum:
        raise ConfigError(f"{name} must be between {minimum} and {maximum}.")
    return parsed


def _write_config_atomically(path: Path, document: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(document, indent=2, ensure_ascii=False) + "\n"
    descriptor, temporary_name = tempfile.mkstemp(
        prefix=f".{path.name}.", suffix=".tmp", dir=path.parent
    )
    temporary_path = Path(temporary_name)
    try:
        with os.fdopen(descriptor, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(payload)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary_path, path)
        if os.name != "nt":
            try:
                directory_fd = os.open(path.parent, os.O_RDONLY)
                try:
                    os.fsync(directory_fd)
                finally:
                    os.close(directory_fd)
            except OSError:
                pass
    except Exception:
        try:
            os.close(descriptor)
        except OSError:
            pass
        try:
            temporary_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _unique_paths(paths: list[Path]) -> list[Path]:
    result: list[Path] = []
    seen: set[str] = set()
    for path in paths:
        normalized = os.path.normcase(str(path.resolve()))
        if normalized not in seen:
            seen.add(normalized)
            result.append(path.resolve())
    return result


def _validate_provider_endpoint(name: str, locality: str, base_url: str) -> None:
    if not base_url:
        return
    from urllib.parse import urlparse

    parsed = urlparse(base_url)
    if not parsed.hostname or parsed.username or parsed.password or parsed.query or parsed.fragment:
        raise ConfigError(f"Provider {name!r} must use a clean base URL without embedded credentials or query parameters.")
    if locality == "local":
        host = (parsed.hostname or "").casefold()
        if host not in {"localhost", "127.0.0.1", "::1"}:
            raise ConfigError(f"Local provider {name!r} must use a loopback endpoint to keep requests on this device.")
        if parsed.scheme not in {"http", "https"}:
            raise ConfigError(f"Provider {name!r} must use HTTP or HTTPS.")
    elif parsed.scheme != "https" and (parsed.hostname or "").casefold() not in {"localhost", "127.0.0.1", "::1"}:
        raise ConfigError(f"Online provider {name!r} must use HTTPS.")
