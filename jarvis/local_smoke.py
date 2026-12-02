"""Run a bounded, temporary end-to-end mission against a loopback model server."""

from __future__ import annotations

import argparse
import ipaddress
import json
import sys
import time
from urllib.error import HTTPError
from urllib.request import HTTPRedirectHandler, Request, build_opener
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import urlsplit

from jarvis.agent import MissionRunner
from jarvis.config import ProviderSettings, Settings
from jarvis.models import create_provider
from jarvis.models.base import ModelProvider, ModelRequest, ModelResponse, provider_capabilities
from jarvis.storage import StateStore
from jarvis.tools.registry import Tool, ToolContext, ToolRegistry


DEFAULT_URL = "http://127.0.0.1:11434"
EXPECTED_VALUE = "jarvis-local-ok"


class _MeasuredProvider:
    """Collect only timing and token counters from one local provider run."""

    def __init__(self, provider: ModelProvider, mission_started: float):
        self.provider = provider
        self.capabilities = provider_capabilities(provider)
        self.mission_started = mission_started
        self.first_response_seconds: float | None = None
        self.requests: list[dict[str, object]] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        started = time.perf_counter()
        try:
            response = self.provider.complete(request)
        except Exception as exc:
            self.requests.append({
                "request_seconds": round(time.perf_counter() - started, 3),
                "error_type": type(exc).__name__,
            })
            raise

        elapsed = time.perf_counter() - started
        if self.first_response_seconds is None:
            # This is the first completed response, not streaming time-to-first-token.
            self.first_response_seconds = round(time.perf_counter() - self.mission_started, 3)
        measurement: dict[str, object] = {"request_seconds": round(elapsed, 3)}
        for source, target in (("input_tokens", "input_tokens"), ("output_tokens", "output_tokens")):
            count = response.usage.get(source)
            if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
                measurement[target] = count
        duration_fields = (
            ("total_duration", "provider_total_seconds"),
            ("load_duration", "model_load_seconds"),
            ("prompt_eval_duration", "prompt_evaluation_seconds"),
            ("eval_duration", "generation_seconds"),
        )
        for source, target in duration_fields:
            nanoseconds = response.raw.get(source)
            if isinstance(nanoseconds, int) and not isinstance(nanoseconds, bool) and nanoseconds >= 0:
                measurement[target] = round(nanoseconds / 1_000_000_000, 3)
        self.requests.append(measurement)
        return response


class _RejectRedirects(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _loaded_model_snapshot(payload: object, model: str) -> dict[str, object]:
    if not isinstance(payload, dict):
        return {"available": False, "error_type": "invalid_response"}
    models = payload.get("models")
    if not isinstance(models, list):
        return {"available": False, "error_type": "invalid_response"}
    selected = next(
        (
            item for item in models[:100]
            if isinstance(item, dict)
            and any(item.get(field) == model for field in ("name", "model"))
        ),
        None,
    )
    if selected is None:
        return {"available": True, "loaded": False, "source": "ollama_api_ps_snapshot"}
    snapshot: dict[str, object] = {
        "available": True,
        "loaded": True,
        "source": "ollama_api_ps_snapshot",
        "is_peak": False,
    }
    for source, target in (("size", "allocated_bytes"), ("size_vram", "vram_bytes"), ("context_length", "context_tokens")):
        value = selected.get(source)
        if isinstance(value, int) and not isinstance(value, bool) and value >= 0:
            snapshot[target] = value
    return snapshot


def _version_snapshot(payload: object) -> dict[str, object]:
    version = payload.get("version") if isinstance(payload, dict) else None
    if isinstance(version, str) and 0 < len(version) <= 100 and not any(char in version for char in "\r\n"):
        return {"available": True, "version": version}
    return {"available": False, "error_type": "invalid_response"}


def _ollama_get_json(base_url: str, path: str) -> dict[str, object]:
    if path not in {"/api/ps", "/api/version"}:
        raise ValueError("Only bounded read-only Ollama endpoints are available to the smoke runner.")
    parsed = urlsplit(base_url)
    request = Request(
        f"{parsed.scheme}://{parsed.netloc}{path}",
        headers={"Accept": "application/json"},
        method="GET",
    )
    opener = build_opener(_RejectRedirects())
    with opener.open(request, timeout=2) as response:
        body = response.read(65_537)
    if len(body) > 65_536:
        raise ValueError("response_too_large")
    payload = json.loads(body)
    if not isinstance(payload, dict):
        raise ValueError("invalid_response")
    return payload


def _ollama_version_snapshot(base_url: str) -> dict[str, object]:
    try:
        return _version_snapshot(_ollama_get_json(base_url, "/api/version"))
    except HTTPError as exc:
        return {"available": False, "error_type": "http_error", "status": exc.code}
    except Exception as exc:
        return {"available": False, "error_type": type(exc).__name__}


def _ollama_loaded_model_snapshot(base_url: str, model: str) -> dict[str, object]:
    try:
        return _loaded_model_snapshot(_ollama_get_json(base_url, "/api/ps"), model)
    except HTTPError as exc:
        return {"available": False, "error_type": "http_error", "status": exc.code}
    except Exception as exc:
        return {"available": False, "error_type": type(exc).__name__}


def _loopback_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        host = ipaddress.ip_address(parsed.hostname or "")
        port = parsed.port  # Accessing .port validates malformed and out-of-range values.
        if port == 0:
            raise ValueError("Port 0 is not a listening model endpoint.")
    except ValueError as exc:
        raise argparse.ArgumentTypeError("Use a valid loopback IP address and port.") from exc
    if (
        parsed.scheme != "http"
        or not host.is_loopback
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
    ):
        raise argparse.ArgumentTypeError("The smoke runner accepts only an http loopback-IP model URL.")
    if parsed.path not in {"", "/", "/api", "/api/chat"}:
        raise argparse.ArgumentTypeError("Use the Ollama API base URL, such as http://127.0.0.1:11434.")
    return value.rstrip("/")


def _confirm(args: dict[str, object], _context: ToolContext) -> dict[str, object]:
    value = args.get("value")
    return {"confirmed": value == EXPECTED_VALUE, "value": value}


def run(model: str, base_url: str, timeout: int) -> dict[str, object]:
    base_url = _loopback_url(base_url)
    provider = ProviderSettings(
        adapter="ollama",
        locality="local",
        base_url=base_url,
        model=model,
        api_key_env="",
        timeout_seconds=timeout,
        context_window_tokens=8_192,
    )
    with TemporaryDirectory(prefix="jarvis-local-smoke-") as temporary:
        root = Path(temporary)
        data_dir = root / "state"
        settings = Settings(
            data_dir=data_dir,
            config_file=root / "config.json",
            allowed_roots=(),
            skills_roots=(),
            excluded_directories=(),
            max_index_file_bytes=1_000_000,
            max_read_bytes=1_000_000,
            max_tool_rounds=3,
            providers={"local-smoke": provider},
            default_provider="local-smoke",
            # The smoke mission needs one tool call and a follow-up model turn.
            # Keep this bounded while leaving room for both context reservations.
            max_mission_model_tokens=8_192,
            max_mission_model_requests=4,
            max_model_output_tokens=128,
        )
        registry = ToolRegistry()
        registry.add(Tool(
            name="smoke.confirm",
            description="Return the supplied value unchanged to verify one harmless tool call.",
            parameters={
                "type": "object",
                "properties": {"value": {"type": "string", "enum": [EXPECTED_VALUE]}},
                "required": ["value"],
                "additionalProperties": False,
            },
            sensitivity="mission_state",
            execute=_confirm,
        ))
        started = time.perf_counter()
        measured_provider = _MeasuredProvider(create_provider(provider), started)
        with StateStore(data_dir / "jarvis.sqlite3") as store:
            runner = MissionRunner(
                settings,
                store,
                "local-smoke",
                provider,
                approve=lambda _tool, _args: False,
                registry=registry,
                provider=measured_provider,
            )
            result = runner.start(
                "Call smoke.confirm exactly once with value 'jarvis-local-ok'. "
                "Then reply with that returned value. Do not claim success unless the tool returned it."
            )
            events = store.list_mission_events(result.mission_id, limit=100)
        tool_events = [
            event for event in events
            if event.get("kind") == "tool_completed"
            and event.get("details", {}).get("tool") == "smoke.confirm"
        ]
        passed = (
            result.status == "completed"
            and result.tool_calls == 1
            and len(tool_events) == 1
            and EXPECTED_VALUE in result.text
        )
        elapsed_seconds = round(time.perf_counter() - started, 3)
        ollama_version = _ollama_version_snapshot(base_url)
        runtime_snapshot = _ollama_loaded_model_snapshot(base_url, model)
        return {
            "passed": passed,
            "provider": "ollama native via loopback",
            "model": model,
            "provider_version": ollama_version,
            "elapsed_seconds": elapsed_seconds,
            "first_model_response_seconds": measured_provider.first_response_seconds,
            "model_requests": measured_provider.requests,
            "runtime_memory_snapshot": runtime_snapshot,
            "model_rounds": result.model_rounds,
            "tool_calls": result.tool_calls,
            "verified_tool_receipts": len(tool_events),
            "mission_status": result.status,
            "error": None if passed else result.text[:500],
        }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--model", required=True, help="Model name already installed in your loopback server")
    parser.add_argument("--url", type=_loopback_url, default=DEFAULT_URL, help=f"Loopback Ollama API base URL (default: {DEFAULT_URL})")
    parser.add_argument("--timeout", type=int, default=120, help="Per-request timeout in seconds (1-600)")
    args = parser.parse_args(argv)
    if not 1 <= args.timeout <= 600:
        parser.error("--timeout must be between 1 and 600 seconds")
    try:
        report = run(args.model, args.url, args.timeout)
    except Exception as exc:
        report = {
            "passed": False,
            "provider": "ollama native via loopback",
            "model": args.model,
            "error": f"{type(exc).__name__}: {str(exc)[:500]}",
        }
    print(json.dumps(report, ensure_ascii=False, indent=2))
    return 0 if report["passed"] else 1


if __name__ == "__main__":
    sys.exit(main())
