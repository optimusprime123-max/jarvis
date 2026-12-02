from __future__ import annotations

from typing import Any

from jarvis.tools.registry import Tool, ToolContext, ToolError, ToolRegistry


def install_mission_tools(registry: ToolRegistry) -> None:
    registry.add(Tool(
        name="mission.get_plan",
        description="Read this mission's durable step plan and current step statuses. Use it when resuming or when earlier context may have been compacted.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        sensitivity="mission_state",
        execute=_get_plan,
    ))
    registry.add(Tool(
        name="mission.set_plan",
        description=(
            "Create or revise this mission's durable plan of 1 to 32 steps. Supply the revision returned by mission.get_plan; "
            "use depends_on step IDs to express prerequisites and allow independent steps to run in parallel. Dependencies must form a DAG. "
            "Unchanged steps retain status only when their definition and prerequisite chain are unchanged."
        ),
        parameters={
            "type": "object",
            "properties": {
                "expected_revision": {"type": "integer", "minimum": 0},
                "steps": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 32,
                    "items": {
                        "type": "object",
                        "properties": {
                            "id": {"type": "string", "minLength": 1, "maxLength": 40, "pattern": "^[a-z][a-z0-9_-]{0,39}$"},
                            "title": {"type": "string", "minLength": 1, "maxLength": 160},
                            "success_condition": {"type": "string", "minLength": 1, "maxLength": 500},
                            "depends_on": {
                                "type": "array",
                                "maxItems": 31,
                                "items": {"type": "string", "minLength": 1, "maxLength": 40, "pattern": "^[a-z][a-z0-9_-]{0,39}$"},
                            },
                        },
                        "required": ["id", "title", "success_condition"],
                        "additionalProperties": False,
                    },
                },
            },
            "required": ["expected_revision", "steps"],
            "additionalProperties": False,
        },
        sensitivity="mission_state",
        execute=_set_plan,
    ))
    registry.add(Tool(
        name="mission.update_step",
        description=(
            "Update one durable plan step. Mark it active before work, waiting_for_user when a decision is needed, "
            "succeeded only after verification and include one or more Jarvis evidence event IDs from successful task-tool receipts; "
            "failed when blocked, or skipped when no longer needed."
        ),
        parameters={
            "type": "object",
            "properties": {
                "expected_revision": {"type": "integer", "minimum": 1},
                "step_id": {"type": "string", "minLength": 1, "maxLength": 40, "pattern": "^[a-z][a-z0-9_-]{0,39}$"},
                "status": {"type": "string", "enum": ["pending", "active", "waiting_for_user", "succeeded", "failed", "skipped"]},
                "note": {"type": "string", "maxLength": 1000},
                "evidence_event_ids": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": 8,
                    "items": {"type": "integer", "minimum": 1},
                },
            },
            "required": ["expected_revision", "step_id", "status"],
            "additionalProperties": False,
        },
        sensitivity="mission_state",
        execute=_update_step,
    ))
    registry.add(Tool(
        name="mission.schedule_resume",
        description=(
            "Schedule one mission continuation for a future time, optionally repeating it a bounded number of times "
            "at a fixed interval after each successful completion. due_at must be ISO 8601 with a timezone. "
            "repeat_interval_seconds must be 60 to 31557600 and repeat_count is 1 to 365 additional runs; provide both or neither. "
            "The runtime is opt-in: use `jarvis scheduler run-due`, keep `jarvis scheduler watch` running for local jobs, or use an OS scheduler to dispatch it. "
            "Online missions require fresh --approve-cloud approval and interactive confirmation for every run."
        ),
        parameters={
            "type": "object",
            "properties": {
                "due_at": {"type": "string", "minLength": 20, "maxLength": 40},
                "instruction": {"type": "string", "minLength": 1, "maxLength": 4000},
                "repeat_interval_seconds": {"type": "integer", "minimum": 60, "maximum": 31557600},
                "repeat_count": {"type": "integer", "minimum": 1, "maximum": 365},
            },
            "required": ["due_at", "instruction"],
            "additionalProperties": False,
        },
        sensitivity="mission_state",
        execute=_schedule_resume,
        approval_required=True,
    ))
    registry.add(Tool(
        name="mission.cancel_schedule",
        description="Cancel this mission's pending scheduled continuation using its schedule ID.",
        parameters={
            "type": "object",
            "properties": {"schedule_id": {"type": "string", "minLength": 12, "maxLength": 12}},
            "required": ["schedule_id"],
            "additionalProperties": False,
        },
        sensitivity="mission_state",
        execute=_cancel_schedule,
    ))


def _get_plan(_args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    return {"mission_id": context.mission_id, **context.store.get_mission_plan(context.mission_id)}


def _set_plan(args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    plan = context.store.set_mission_plan(context.mission_id, args["expected_revision"], args["steps"])
    return {"mission_id": context.mission_id, **plan}


def _update_step(args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    plan = context.store.update_mission_step(
        context.mission_id,
        args["expected_revision"],
        args["step_id"],
        args["status"],
        args.get("note", ""),
        args.get("evidence_event_ids"),
    )
    return {"mission_id": context.mission_id, **plan}


def _schedule_resume(args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    if context.privacy.provider == "online" and not context.privacy.prompt_approved_for_cloud:
        raise ToolError("Scheduling an online continuation requires approval to share this mission with its provider.")
    return context.store.schedule_mission_resume(
        context.mission_id,
        args["due_at"],
        args["instruction"],
        repeat_interval_seconds=args.get("repeat_interval_seconds"),
        repeat_count=args.get("repeat_count", 0),
    )


def _cancel_schedule(args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    cancelled = context.store.cancel_mission_schedule(args["schedule_id"], context.mission_id)
    return {"schedule_id": args["schedule_id"], "cancelled": cancelled}
