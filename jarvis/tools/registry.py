from __future__ import annotations

import hashlib
import json
import re
from copy import deepcopy
from dataclasses import dataclass
from threading import Event
from typing import Any, Callable
from uuid import uuid4

from jarvis.config import Settings
from jarvis.privacy import MissionPrivacy, PrivacyError
from jarvis.storage import StateStore


class ToolError(RuntimeError):
    pass


@dataclass
class ToolContext:
    settings: Settings
    store: StateStore
    privacy: MissionPrivacy
    mission_id: str
    actor: str | None = None
    call_id: str | None = None
    last_event_id: int | None = None
    cancellation_event: Event | None = None
    workspace_files: dict[str, str] | None = None
    claim_assessor: Callable[[str, list[dict[str, Any]]], dict[str, Any]] | None = None


@dataclass
class Tool:
    name: str
    description: str
    parameters: dict[str, Any]
    sensitivity: str
    execute: Callable[[dict[str, Any], ToolContext], Any]
    approval_required: bool = False
    argument_grants: dict[str, dict[str, str]] | None = None

    def available_to(self, privacy: MissionPrivacy) -> bool:
        """Expose a scoped tool when at least one declared source is granted."""
        if self.argument_grants:
            grants = {grant for choices in self.argument_grants.values() for grant in choices.values()}
            return any(privacy.permits_tool(grant) for grant in grants)
        return privacy.permits_tool(self.sensitivity)

    def permits_arguments(self, arguments: dict[str, Any], privacy: MissionPrivacy) -> bool:
        """Check the exact grants selected in an argument before execution."""
        if not self.argument_grants:
            return True
        for argument_name, choices in self.argument_grants.items():
            selected = arguments.get(argument_name, [])
            values = selected if isinstance(selected, list) else [selected]
            for value in values:
                grant = choices.get(value)
                if grant is None or not privacy.permits_tool(grant):
                    return False
        return True

    def provider_schema(self, privacy: MissionPrivacy | None = None) -> dict[str, Any]:
        parameters = self.parameters
        if privacy is not None and self.argument_grants:
            parameters = deepcopy(self.parameters)
            properties = parameters.get("properties", {})
            for argument_name, choices in self.argument_grants.items():
                argument_schema = properties.get(argument_name)
                if not isinstance(argument_schema, dict):
                    continue
                value_schema = argument_schema.get("items") if argument_schema.get("type") == "array" else argument_schema
                if not isinstance(value_schema, dict):
                    continue
                granted_values = [value for value, grant in choices.items() if privacy.permits_tool(grant)]
                declared_values = value_schema.get("enum")
                if isinstance(declared_values, list):
                    granted_values = [value for value in declared_values if value in granted_values]
                value_schema["enum"] = granted_values
        return {
            "type": "function",
            "function": {
                "name": self.name,
                "description": self.description,
                "parameters": parameters,
            },
        }


class ToolRegistry:
    def __init__(self) -> None:
        self._tools: dict[str, Tool] = {}

    def add(self, tool: Tool) -> None:
        if tool.name in self._tools:
            raise ValueError(f"Duplicate tool name: {tool.name}")
        self._tools[tool.name] = tool

    def schemas(self, privacy: MissionPrivacy) -> list[dict[str, Any]]:
        return [
            tool.provider_schema(privacy)
            for tool in self._tools.values()
            if tool.available_to(privacy)
        ]

    def execute(
        self,
        name: str,
        arguments: dict[str, Any],
        context: ToolContext,
        approve: Callable[[Tool, dict[str, Any]], bool],
    ) -> Any:
        context.last_event_id = None
        tool = self._tools.get(name)
        if tool is None:
            raise ToolError(f"Unknown tool: {name}")
        if not tool.available_to(context.privacy):
            raise PrivacyError(f"Tool {name} is blocked by this mission's data-sharing policy.")
        _validate_arguments(tool.parameters, arguments)
        if not tool.permits_arguments(arguments, context.privacy):
            raise PrivacyError(f"The requested source scope for {name} is blocked by this mission's data-sharing policy.")
        details = {"tool": name}
        if context.actor:
            details["actor"] = context.actor
        if context.call_id:
            details["call_id"] = context.call_id
        authorization_details: dict[str, Any] = {}
        effect_identity: tuple[str, str, str] | None = None
        if tool.approval_required:
            arguments_sha256 = _arguments_sha256(arguments)
            actor = context.actor or "lead"
            call_id = context.call_id or uuid4().hex
            effect_identity = (actor, call_id, arguments_sha256)
            details.update({"actor": actor, "call_id": call_id})
            authorization_details = {
                "sensitivity": tool.sensitivity,
                "arguments_sha256": arguments_sha256,
            }
            context.store.begin_tool_effect(
                context.mission_id, actor, call_id, name, tool.sensitivity, arguments_sha256
            )
            try:
                approved = approve(tool, arguments)
            except Exception:
                context.store.invalidate_tool_effect(
                    context.mission_id, actor, call_id, arguments_sha256, "approval_callback_failed"
                )
                raise
            if not isinstance(approved, bool):
                context.store.invalidate_tool_effect(
                    context.mission_id, actor, call_id, arguments_sha256, "approval_callback_returned_non_boolean"
                )
                raise ToolError("The approval callback must return a boolean decision; refusing to execute.")
            try:
                approved_arguments_sha256 = _arguments_sha256(arguments)
            except (TypeError, ValueError, RecursionError):
                approved_arguments_sha256 = None
            if approved_arguments_sha256 != arguments_sha256:
                context.store.invalidate_tool_effect(
                    context.mission_id,
                    actor,
                    call_id,
                    arguments_sha256,
                    "arguments_changed_during_approval",
                )
                raise ToolError("Tool arguments changed during approval; refusing to execute the unreviewed action.")
            decision_event_id = context.store.decide_tool_effect(
                context.mission_id, actor, call_id, arguments_sha256, approved
            )
            authorization_details["approval_event_id"] = decision_event_id
            if not approved:
                context.store.add_event(
                    context.mission_id,
                    "tool_denied",
                    {**details, **authorization_details},
                )
                return {"status": "denied", "message": "The user declined this action."}
            context.store.start_tool_effect(context.mission_id, actor, call_id, arguments_sha256)
        try:
            result = tool.execute(arguments, context)
        except Exception as exc:
            if effect_identity is not None:
                actor, call_id, arguments_sha256 = effect_identity
                context.store.fail_tool_effect(
                    context.mission_id, actor, call_id, arguments_sha256, str(exc)[:500]
                )
            else:
                context.store.add_event(
                    context.mission_id,
                    "tool_error",
                    {**details, "error": str(exc)[:500]},
                )
            raise
        if effect_identity is not None:
            actor, call_id, arguments_sha256 = effect_identity
            context.last_event_id = context.store.complete_tool_effect(
                context.mission_id, actor, call_id, arguments_sha256, type(result).__name__
            )
        else:
            context.last_event_id = context.store.add_event(
                context.mission_id,
                "tool_completed",
                {**details, "result_type": type(result).__name__},
            )
        if tool.sensitivity == "user_memory" and name in {"memory.list", "memory.search", "memory.read"}:
            context.store.add_event(
                context.mission_id,
                "memory_context_accessed",
                {"tool": name, "memory_refs": _memory_references(name, result)},
            )
        return result

    def get(self, name: str) -> Tool | None:
        return self._tools.get(name)

    def names(self) -> tuple[str, ...]:
        return tuple(sorted(self._tools))


def tool_message(result: Any) -> str:
    return json.dumps(result, ensure_ascii=False, separators=(",", ":"))


def _arguments_sha256(arguments: dict[str, Any]) -> str:
    canonical = json.dumps(
        arguments,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
        allow_nan=False,
    ).encode("utf-8")
    return hashlib.sha256(canonical).hexdigest()


def _memory_references(tool_name: str, result: Any) -> list[dict[str, int]]:
    """Keep a durable retrieval receipt without copying private memory text."""
    if not isinstance(result, dict):
        return []
    if tool_name == "memory.read":
        memory = result.get("memory")
        candidates = [memory] if isinstance(memory, dict) else []
    else:
        candidates = result.get("memories", [])
        if not isinstance(candidates, list):
            return []
    references: list[dict[str, int]] = []
    seen: set[int] = set()
    for memory in candidates[:50]:
        if not isinstance(memory, dict):
            continue
        memory_id = memory.get("memory_id", memory.get("id"))
        revision = memory.get("revision")
        if (
            type(memory_id) is not int or memory_id < 1
            or type(revision) is not int or revision < 1
            or memory_id in seen
        ):
            continue
        references.append({"memory_id": memory_id, "revision": revision})
        seen.add(memory_id)
    return references


def _validate_arguments(schema: dict[str, Any], value: dict[str, Any]) -> None:
    if not isinstance(value, dict):
        raise ToolError("Tool arguments must be a JSON object.")
    if schema.get("type") != "object":
        raise ToolError("Only object tool schemas are supported.")
    _validate_value("arguments", schema, value)


def _validate_value(label: str, schema: dict[str, Any], value: Any) -> None:
    expected = schema.get("type")
    validators = {
        "string": lambda x: isinstance(x, str),
        "integer": lambda x: isinstance(x, int) and not isinstance(x, bool),
        "number": lambda x: isinstance(x, (int, float)) and not isinstance(x, bool),
        "boolean": lambda x: isinstance(x, bool),
        "array": lambda x: isinstance(x, list),
        "object": lambda x: isinstance(x, dict),
    }
    if expected in validators and not validators[expected](value):
        raise ToolError(f"Argument {label!r} must be {expected}.")
    if "enum" in schema and value not in schema["enum"]:
        raise ToolError(f"Argument {label!r} must be one of {schema['enum']}.")
    if isinstance(value, str):
        if len(value) > int(schema.get("maxLength", 100_000)):
            raise ToolError(f"Argument {label!r} is too long.")
        if len(value) < int(schema.get("minLength", 0)):
            raise ToolError(f"Argument {label!r} is too short.")
        pattern = schema.get("pattern")
        if isinstance(pattern, str) and re.search(pattern, value) is None:
            raise ToolError(f"Argument {label!r} does not match the required format.")
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        if "minimum" in schema and value < schema["minimum"]:
            raise ToolError(f"Argument {label!r} is below its minimum.")
        if "maximum" in schema and value > schema["maximum"]:
            raise ToolError(f"Argument {label!r} is above its maximum.")
    if isinstance(value, list):
        if len(value) > int(schema.get("maxItems", 1000)):
            raise ToolError(f"Argument {label!r} has too many items.")
        if len(value) < int(schema.get("minItems", 0)):
            raise ToolError(f"Argument {label!r} has too few items.")
        item_schema = schema.get("items")
        if isinstance(item_schema, dict):
            for index, item in enumerate(value):
                _validate_value(f"{label}[{index}]", item_schema, item)
    if isinstance(value, dict):
        properties = schema.get("properties", {})
        required = schema.get("required", [])
        missing = [key for key in required if key not in value]
        if missing:
            raise ToolError(f"Missing required argument(s) in {label}: {', '.join(missing)}")
        if schema.get("additionalProperties") is False:
            extra = [key for key in value if key not in properties]
            if extra:
                raise ToolError(f"Unexpected argument(s) in {label}: {', '.join(extra)}")
        for key, item in value.items():
            spec = properties.get(key)
            if isinstance(spec, dict):
                _validate_value(f"{label}.{key}", spec, item)
