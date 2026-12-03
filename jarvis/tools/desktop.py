from __future__ import annotations

import math
import re
import time
from typing import Any

from jarvis.tools.registry import Tool, ToolContext, ToolRegistry
from jarvis.tools.screenshots import capture_window_image
from jarvis.tools.uia_controls import find_named_control, set_form_control_value, set_named_edit_value


def add_window_target_parameters(registry: ToolRegistry, tool_names: tuple[str, ...]) -> None:
    """Add stable window identity fields while retaining title-based compatibility."""
    for name in tool_names:
        tool = registry.get(name)
        if tool is None:
            continue
        properties = tool.parameters.setdefault("properties", {})
        properties["hwnd"] = {
            "type": "integer", "minimum": 1,
        }
        required = tool.parameters.get("required")
        if isinstance(required, list):
            tool.parameters["required"] = [field for field in required if field != "title"]


def install_desktop_tools(registry: ToolRegistry) -> None:
    registry.add(Tool(
        name="desktop.list_windows",
        description="List visible windows on the current Windows desktop. Window titles and UI details are private local state.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        sensitivity="desktop_state",
        execute=_list_windows,
    ))
    registry.add(Tool(
        name="desktop.inspect_window",
        description="Inspect visible UI Automation controls in a window selected by its title substring.",
        parameters={"type": "object", "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 300}, "limit": {"type": "integer"}}, "required": ["title"], "additionalProperties": False},
        sensitivity="desktop_state",
        execute=_inspect_window,
    ))
    registry.add(Tool(
        name="desktop.capture_window",
        description="Capture a bounded screenshot of one visible desktop window so a vision-capable model can inspect its visual state. The screenshot may contain private data and follows the desktop-sharing privacy gate.",
        parameters={
            "type": "object",
            "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 300}},
            "required": ["title"],
            "additionalProperties": False,
        },
        sensitivity="desktop_state",
        execute=_capture_window,
    ))
    registry.add(Tool(
        name="desktop.observe_window",
        description=(
            "Get one visible window's UI Automation controls and, only when requested, a bounded screenshot. "
            "Read-only desktop state follows the mission's desktop-sharing privacy gate."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "limit": {"type": "integer", "minimum": 1, "maximum": 150},
                "include_screenshot": {"type": "boolean"},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        sensitivity="desktop_state",
        execute=_observe_window,
    ))
    registry.add(Tool(
        name="desktop.wait_for_control",
        description=(
            "After a desktop action, wait briefly for one exact UI Automation control to become visible or absent. "
            "This is read-only and returns verified=false on timeout or incomplete observation; it never repeats the action."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "control": {"type": "string", "minLength": 1, "maxLength": 300},
                "condition": {"type": "string", "enum": ["visible", "absent"]},
                "timeout_seconds": {"type": "number", "minimum": 0, "maximum": 15},
                "poll_interval_ms": {"type": "integer", "minimum": 100, "maximum": 2000},
            },
            "required": ["title", "control", "condition"],
            "additionalProperties": False,
        },
        sensitivity="desktop_state",
        execute=_wait_for_control,
    ))
    registry.add(Tool(
        name="desktop.click_control",
        description="Click one uniquely named enabled UI Automation control in a window. This changes the computer and always asks the user first.",
        parameters={"type": "object", "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 300}, "control": {"type": "string", "minLength": 1, "maxLength": 300}}, "required": ["title", "control"], "additionalProperties": False},
        sensitivity="desktop_action",
        execute=_click_control,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.click_at",
        description="Click a pixel coordinate relative to a uniquely selected window. This changes the computer and always asks the user first.",
        parameters={"type": "object", "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 300}, "x": {"type": "integer"}, "y": {"type": "integer"}}, "required": ["title", "x", "y"], "additionalProperties": False},
        sensitivity="desktop_action",
        execute=_click_at,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.set_text_field",
        description=(
            "Set and verify one exact visible UIA text field by accessible name or automation ID in any app. "
            "Password fields are blocked; this does not submit forms. Always asks for approval."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "field": {"type": "string", "minLength": 1, "maxLength": 300},
                "value": {"type": "string", "maxLength": 4000},
            },
            "required": ["title", "field", "value"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_set_text_field,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.set_form_control",
        description=(
            "Set one exact visible UIA checkbox or dropdown, then verify its state. For checkbox, value is checked or unchecked; "
            "for dropdown, value is an exact option. Always asks for approval."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "field": {"type": "string", "minLength": 1, "maxLength": 300},
                "control_type": {"type": "string", "enum": ["checkbox", "dropdown"]},
                "value": {"type": "string", "minLength": 1, "maxLength": 300},
            },
            "required": ["title", "field", "control_type", "value"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_set_form_control,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.type_text",
        description="Type literal keystrokes into a focused control. Use desktop.set_text_field when UI Automation exposes the exact field. Always asks for approval.",
        parameters={"type": "object", "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 300}, "text": {"type": "string", "maxLength": 20000}}, "required": ["title", "text"], "additionalProperties": False},
        sensitivity="desktop_action",
        execute=_type_text,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.press_keys",
        description="Press a simple key or modifier combination in a selected window, such as CTRL+L or ENTER. Always asks the user first.",
        parameters={"type": "object", "properties": {"title": {"type": "string", "minLength": 1, "maxLength": 300}, "keys": {"type": "string", "minLength": 1, "maxLength": 40}}, "required": ["title", "keys"], "additionalProperties": False},
        sensitivity="desktop_action",
        execute=_press_keys,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.scroll",
        description="Scroll a visible window at a point, or at its center by default. Scroll direction and amount are bounded; always asks the user first.",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "direction": {"type": "string", "enum": ["up", "down"]},
                "amount": {"type": "integer", "minimum": 1, "maximum": 10},
                "x": {"type": "integer"},
                "y": {"type": "integer"},
            },
            "required": ["title", "direction"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_scroll,
        approval_required=True,
    ))
    registry.add(Tool(
        name="desktop.drag",
        description="Drag between two points inside one visible window. Both points are checked against the window bounds; always asks the user first.",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "start_x": {"type": "integer", "minimum": 0},
                "start_y": {"type": "integer", "minimum": 0},
                "end_x": {"type": "integer", "minimum": 0},
                "end_y": {"type": "integer", "minimum": 0},
            },
            "required": ["title", "start_x", "start_y", "end_x", "end_y"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_drag,
        approval_required=True,
    ))
    add_window_target_parameters(registry, (
        "desktop.inspect_window", "desktop.capture_window", "desktop.observe_window", "desktop.wait_for_control",
        "desktop.click_control", "desktop.click_at", "desktop.set_text_field", "desktop.set_form_control",
        "desktop.type_text", "desktop.press_keys", "desktop.scroll", "desktop.drag",
    ))


def _desktop() -> Any:
    try:
        from pywinauto import Desktop
    except ImportError as exc:
        raise RuntimeError("Windows desktop tools require the optional dependency: pip install 'jarvis-local[desktop]'.") from exc
    return Desktop(backend="uia")


def _window_hwnd(window: Any) -> int | None:
    try:
        value = getattr(window, "handle", None)
        if value is None:
            value = getattr(window.element_info, "handle", None)
        result = int(value)
        return result if result > 0 else None
    except (AttributeError, TypeError, ValueError, OSError):
        return None


def _window_matches(window: Any, title: str | None, hwnd: int | None, process_id: int | None) -> bool:
    try:
        if hwnd is not None:
            if _window_hwnd(window) != hwnd:
                return False
            return process_id is None or int(window.element_info.process_id) == process_id
        if process_id is not None and int(window.element_info.process_id) != process_id:
            return False
        if title is not None and title.strip().casefold() not in str(window.window_text()).casefold():
            return False
        return True
    except (AttributeError, TypeError, ValueError, OSError):
        return False


def _unique_windows_by_hwnd(windows: list[Any]) -> list[Any]:
    unique: list[Any] = []
    seen: set[int] = set()
    for window in windows:
        hwnd = _window_hwnd(window)
        if hwnd is not None:
            if hwnd in seen:
                continue
            seen.add(hwnd)
        unique.append(window)
    return unique


def _validate_window_target(title: str | None, hwnd: int | None, process_id: int | None) -> None:
    if title is not None and (not isinstance(title, str) or not title.strip()):
        raise ValueError("Window title must be a non-empty string when provided.")
    for name, value in (("hwnd", hwnd), ("process_id", process_id)):
        if value is not None and (isinstance(value, bool) or not isinstance(value, int) or value <= 0):
            raise ValueError(f"{name} must be a positive integer when provided.")
    if title is None and hwnd is None and process_id is None:
        raise ValueError("Provide hwnd, process_id, or a unique title to select a window.")


def _find_window(
    title: str | None = None,
    *,
    hwnd: int | None = None,
    process_id: int | None = None,
) -> Any:
    _validate_window_target(title, hwnd, process_id)
    matches = _unique_windows_by_hwnd([
        window for window in _desktop().windows(visible_only=True)
        if _window_matches(window, title, hwnd, process_id)
    ])
    if not matches:
        identity = {key: value for key, value in (("hwnd", hwnd), ("process_id", process_id), ("title", title)) if value is not None}
        raise LookupError(f"No visible window matched the supplied identity {identity}.")
    if len(matches) > 1:
        choices = []
        for window in matches[:8]:
            try:
                choices.append({
                    "title": str(window.window_text())[:250],
                    "process_id": int(window.element_info.process_id),
                    "hwnd": _window_hwnd(window),
                })
            except (AttributeError, TypeError, ValueError, OSError):
                continue
        raise LookupError(f"Window target is ambiguous; select an exact hwnd from the matches: {choices}")
    return matches[0]


def _window_from_args(args: dict[str, Any]) -> Any:
    if args.get("hwnd") is None:
        return _find_window(args.get("title"))
    return _find_window(args.get("title"), hwnd=args["hwnd"])


def _list_windows(_args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    result = []
    seen_hwnds: set[int] = set()
    for window in _desktop().windows(visible_only=True):
        try:
            title = str(window.window_text()).strip()
            if not title:
                continue
            info = window.element_info
            hwnd = _window_hwnd(window)
            if hwnd is not None:
                if hwnd in seen_hwnds:
                    continue
                seen_hwnds.add(hwnd)
            result.append({
                "title": title[:300],
                "process_id": int(info.process_id),
                "hwnd": hwnd,
                "class_name": str(info.class_name)[:160],
            })
        except Exception:
            continue
    return {"windows": result[:100], "count": min(len(result), 100)}


def _inspect_window(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    limit = max(1, min(int(args.get("limit", 80)), 150))
    return {"window": str(window.window_text()), **_inspect_controls(window, limit)}


def _inspect_controls(window: Any, limit: int) -> dict[str, Any]:
    controls = []
    for control in window.descendants():
        if len(controls) >= limit:
            break
        try:
            info = control.element_info
            name = str(info.name or "").strip()
            control_type = str(info.control_type or "")
            if not name and control_type not in {"Edit", "Document", "Pane", "Group", "Tab", "List", "Tree", "Table"}:
                continue
            rect = info.rectangle
            controls.append({
                "name": name[:250],
                "control_type": control_type[:80],
                "automation_id": str(info.automation_id or "")[:160],
                "enabled": bool(info.enabled),
                "visible": bool(info.visible),
                "rectangle": {"left": int(rect.left), "top": int(rect.top), "right": int(rect.right), "bottom": int(rect.bottom)},
            })
        except Exception:
            continue
    return {"controls": controls, "count": len(controls)}


def _capture_window(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    return {
        "captured": True,
        "window": str(window.window_text())[:300],
        **capture_window_image(window),
    }


def _observe_window(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    """Collect accessibility state and an optional visual layer from one window handle."""
    window = _window_from_args(args)
    title = str(window.window_text())[:300]
    limit = max(1, min(int(args.get("limit", 80)), 150))
    include_screenshot = bool(args.get("include_screenshot", False))

    layers: dict[str, dict[str, Any]] = {}
    result: dict[str, Any] = {"window": title, "layers": layers}

    started = time.perf_counter()
    try:
        layers["uia"] = {
            "status": "available",
            **_inspect_controls(window, limit),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    except Exception as exc:
        layers["uia"] = {
            "status": "unavailable",
            "error": type(exc).__name__,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }

    if include_screenshot:
        started = time.perf_counter()
        try:
            screenshot = capture_window_image(window)
            result.update(screenshot)
            result["captured"] = True
            layers["screenshot"] = {
                "status": "available",
                "width": screenshot["width"],
                "height": screenshot["height"],
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            }
        except Exception as exc:
            layers["screenshot"] = {
                "status": "unavailable",
                "error": type(exc).__name__,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            }
    else:
        layers["screenshot"] = {"status": "not_requested", "elapsed_ms": 0}

    statuses = [layer["status"] for layer in layers.values()]
    available = sum(status == "available" for status in statuses)
    requested = sum(status != "not_requested" for status in statuses)
    result["status"] = "complete" if available == requested else "partial" if available else "unavailable"
    return result


def _wait_for_control(args: dict[str, Any], context: ToolContext | None) -> dict[str, Any]:
    """Wait for an exact visible control state without ever retrying an action."""
    condition = args["condition"]
    if condition not in {"visible", "absent"}:
        raise ValueError("Condition must be 'visible' or 'absent'.")
    timeout = float(args.get("timeout_seconds", 5))
    if not math.isfinite(timeout) or timeout < 0 or timeout > 15:
        raise ValueError("Timeout must be between 0 and 15 seconds.")
    interval_ms = int(args.get("poll_interval_ms", 250))
    if not 100 <= interval_ms <= 2000:
        raise ValueError("Poll interval must be between 100 and 2000 milliseconds.")

    started = time.monotonic()
    deadline = started + timeout
    last_status = "window_not_found"
    last_match_count = 0
    window_title = ""
    cancellation = getattr(context, "cancellation_event", None)

    while True:
        if cancellation is not None and cancellation.is_set():
            return {
                "verified": False,
                "status": "cancelled",
                "condition": condition,
                "control": args["control"],
                "window": window_title,
                "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
            }
        try:
            window = _window_from_args(args)
        except LookupError as exc:
            if "ambiguous" in str(exc).casefold():
                return {
                    "verified": False,
                    "status": "ambiguous_window",
                    "condition": condition,
                    "control": args["control"],
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                }
            last_status = "window_not_found"
        else:
            window_title = str(window.window_text())[:300]
            last_match_count, scan_complete = _count_visible_named_controls(window, args["control"])
            condition_met = last_match_count > 0 if condition == "visible" else last_match_count == 0
            if condition_met and (condition == "visible" or scan_complete):
                return {
                    "verified": True,
                    "status": "condition_met",
                    "condition": condition,
                    "control": args["control"],
                    "match_count": last_match_count,
                    "window": window_title,
                    "elapsed_ms": round((time.monotonic() - started) * 1000, 2),
                }
            last_status = "observation_incomplete" if not scan_complete else "condition_not_met"

        now = time.monotonic()
        if now >= deadline:
            return {
                "verified": False,
                "status": last_status,
                "condition": condition,
                "control": args["control"],
                "match_count": last_match_count,
                "window": window_title,
                "elapsed_ms": round((now - started) * 1000, 2),
            }
        time.sleep(min(interval_ms / 1000, deadline - now))


def _count_visible_named_controls(window: Any, selector: str) -> tuple[int, bool]:
    """Return an exact-name match count and whether the entire bounded tree was scanned."""
    needle = selector.strip().casefold()
    count = 0
    complete = True
    controls_seen = 0
    try:
        controls = window.descendants()
        for control in controls:
            controls_seen += 1
            if controls_seen > 5000:
                complete = False
                break
            try:
                info = control.element_info
                if str(info.name or "").strip().casefold() == needle and bool(info.visible):
                    count += 1
            except Exception:
                complete = False
    except Exception:
        complete = False
    return count, complete


def _click_control(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    needle = args["control"].strip().casefold()
    matches = []
    for control in window.descendants():
        try:
            if str(control.element_info.name or "").strip().casefold() == needle and control.is_enabled() and control.is_visible():
                matches.append(control)
        except Exception:
            continue
    if len(matches) != 1:
        raise LookupError(f"Expected one enabled visible control named {args['control']!r}; found {len(matches)}. Inspect the window and choose a unique control.")
    matches[0].click_input()
    return {"clicked": args["control"], "window": str(window.window_text())}


def _click_at(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    rect = window.rectangle()
    x, y = int(args["x"]), int(args["y"])
    if x < 0 or y < 0 or x >= rect.width() or y >= rect.height():
        raise ValueError(f"Coordinates must be within the window bounds ({rect.width()}x{rect.height()}).")
    window.click_input(coords=(x, y))
    return {"clicked_at": {"x": x, "y": y}, "window": str(window.window_text())}


def _type_text(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    window.set_focus()
    text = args["text"]
    # Pywinauto uses brace expressions for special keys. Escape braces so this
    # action inserts the requested text literally instead of interpreting it.
    escaped = text.replace("{", "{{}").replace("}", "{}}")
    from pywinauto.keyboard import send_keys

    send_keys(escaped, with_spaces=True, pause=0.001)
    return {"typed_characters": len(text), "window": str(window.window_text())}


def _set_text_field(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    field_result = set_named_edit_value(window, args["field"], args["value"], label="desktop text field")
    return {"filled": args["field"], **field_result, "window": str(window.window_text())}


def _set_form_control(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    control_types = {"checkbox": ("CheckBox",), "dropdown": ("ComboBox",)}
    control = find_named_control(
        window,
        args["field"],
        control_types=control_types[args["control_type"]],
        label=args["control_type"],
    )
    result = set_form_control_value(control, args["control_type"], args["value"])
    return {"field": args["field"], "control_type": args["control_type"], **result, "window": str(window.window_text())}


def _press_keys(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    pieces = [part.strip().upper() for part in re.split(r"\s*\+\s*", args["keys"]) if part.strip()]
    allowed = {"CTRL", "CONTROL", "ALT", "SHIFT", "WIN", "ENTER", "TAB", "ESC", "ESCAPE", "SPACE", "BACKSPACE", "DELETE", "HOME", "END", "PAGEUP", "PAGEDOWN", "UP", "DOWN", "LEFT", "RIGHT"}
    allowed.update({chr(code) for code in range(ord("A"), ord("Z") + 1)})
    allowed.update(str(number) for number in range(10))
    allowed.update(f"F{number}" for number in range(1, 25))
    if not pieces or any(part not in allowed for part in pieces):
        raise ValueError("Only named keys and CTRL/ALT/SHIFT/WIN combinations are allowed.")
    modifiers = {"CTRL": "^", "CONTROL": "^", "ALT": "%", "SHIFT": "+", "WIN": "#"}
    key_names = {"PAGEUP": "PGUP", "PAGEDOWN": "PGDN", "ESCAPE": "ESC", "CONTROL": "CTRL"}
    prefix = "".join(modifiers.get(part, "") for part in pieces[:-1])
    final_key = key_names.get(pieces[-1], pieces[-1])
    if prefix and len(final_key) == 1 and final_key.isalnum():
        sequence = prefix + final_key.casefold()
    else:
        sequence = prefix + "{" + final_key + "}"
    window.set_focus()
    from pywinauto.keyboard import send_keys

    send_keys(sequence, pause=0.001)
    return {"keys_pressed": "+".join(pieces), "window": str(window.window_text())}


def _scroll(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    rect = window.rectangle()
    has_x, has_y = "x" in args, "y" in args
    if has_x != has_y:
        raise ValueError("Provide both x and y to choose a scroll point, or omit both to use the window center.")
    if has_x:
        x, y = int(args["x"]), int(args["y"])
        _validate_point(x, y, rect.width(), rect.height())
    else:
        x, y = rect.width() // 2, rect.height() // 2
    amount = max(1, min(int(args.get("amount", 3)), 10))
    direction = args["direction"]
    if direction not in {"up", "down"}:
        raise ValueError("Scroll direction must be 'up' or 'down'.")

    from pywinauto.mouse import scroll

    window.set_focus()
    scroll(
        coords=(int(rect.left) + x, int(rect.top) + y),
        wheel_dist=amount if direction == "up" else -amount,
    )
    return {"scrolled": direction, "amount": amount, "window": str(window.window_text())}


def _drag(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window = _window_from_args(args)
    rect = window.rectangle()
    start = (int(args["start_x"]), int(args["start_y"]))
    end = (int(args["end_x"]), int(args["end_y"]))
    width, height = rect.width(), rect.height()
    _validate_point(start[0], start[1], width, height)
    _validate_point(end[0], end[1], width, height)
    source = (int(rect.left) + start[0], int(rect.top) + start[1])
    destination = (int(rect.left) + end[0], int(rect.top) + end[1])
    window.set_focus()
    window.drag_mouse_input(dst=destination, src=source, button="left", absolute=True)
    return {"dragged_from": {"x": start[0], "y": start[1]}, "dragged_to": {"x": end[0], "y": end[1]}, "window": str(window.window_text())}


def _validate_point(x: int, y: int, width: int, height: int) -> None:
    if width <= 0 or height <= 0:
        raise ValueError("The selected window has no usable area.")
    if x < 0 or y < 0 or x >= width or y >= height:
        raise ValueError(f"Coordinates must be within the window bounds ({width}x{height}).")
