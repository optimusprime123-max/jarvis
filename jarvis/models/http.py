from __future__ import annotations

import json
import os
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

from jarvis.config import ProviderSettings
from jarvis.models.base import ModelError


MAX_PROVIDER_JSON_BYTES = 16_000_000


def api_key(settings: ProviderSettings, *, required: bool) -> str:
    key = os.environ.get(settings.api_key_env, "").strip() if settings.api_key_env else ""
    if required and not key:
        env_name = settings.api_key_env or "provider-specific environment variable"
        raise ModelError(f"Missing provider credential. Set {env_name} in your environment; Jarvis never stores API keys in config.json.")
    return key


def post_json(url: str, payload: dict[str, Any], headers: dict[str, str], timeout: int) -> dict[str, Any]:
    body = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    if len(body) > MAX_PROVIDER_JSON_BYTES:
        raise ModelError(f"Provider request exceeds Jarvis's {MAX_PROVIDER_JSON_BYTES} byte limit.")
    request = Request(url, data=body, headers={"Content-Type": "application/json", **headers}, method="POST")
    try:
        with urlopen(request, timeout=timeout) as response:
            raw = response.read(MAX_PROVIDER_JSON_BYTES + 1)
            if len(raw) > MAX_PROVIDER_JSON_BYTES:
                raise ModelError(f"Provider response exceeds Jarvis's {MAX_PROVIDER_JSON_BYTES} byte limit.")
    except HTTPError as exc:
        try:
            detail = exc.read(4_000).decode("utf-8", errors="replace")
        except OSError:
            detail = ""
        raise ModelError(f"Provider returned HTTP {exc.code}: {detail[:1200]}") from exc
    except (URLError, TimeoutError, OSError) as exc:
        raise ModelError(f"Could not reach model provider at {url}: {exc}") from exc
    try:
        result = json.loads(raw.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise ModelError("Provider returned invalid JSON.") from exc
    if not isinstance(result, dict):
        raise ModelError("Provider returned a JSON value that was not an object.")
    return result


def usage_counts(value: Any, prompt_key: str, output_key: str) -> dict[str, int]:
    if not isinstance(value, dict):
        return {}
    result: dict[str, int] = {}
    for name, key in (("input_tokens", prompt_key), ("output_tokens", output_key)):
        try:
            result[name] = int(value.get(key, 0))
        except (TypeError, ValueError):
            pass
    return result
