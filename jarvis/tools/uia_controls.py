from __future__ import annotations

from typing import Any


def find_named_control(
    window: Any,
    selector: str,
    *,
    control_types: tuple[str, ...],
    label: str,
) -> Any:
    """Return one enabled, visible UIA control selected by exact name or automation ID."""
    needle = selector.strip().casefold()
    matches = []
    for control in window.descendants():
        try:
            info = control.element_info
            if str(info.control_type or "") not in control_types:
                continue
            if (
                str(info.name or "").strip().casefold() != needle
                and str(info.automation_id or "").strip().casefold() != needle
            ):
                continue
            if bool(info.enabled) and bool(info.visible):
                matches.append(control)
        except Exception:
            continue

    if len(matches) != 1:
        raise LookupError(
            f"Expected one visible enabled {label} named or identified as {selector!r}; found {len(matches)}. "
            "Inspect the window and choose an exact unique control name or automation ID."
        )
    return matches[0]


def set_named_edit_value(window: Any, selector: str, value: str, *, label: str) -> dict[str, Any]:
    """Set one visible, uniquely identified, non-password UIA Edit control and verify it."""
    control = find_named_control(window, selector, control_types=("Edit",), label=label)
    try:
        is_password = bool(control.element_info.element.CurrentIsPassword)
    except Exception as exc:
        raise RuntimeError(
            f"Jarvis could not determine whether this {label} is a password field; nothing was changed."
        ) from exc
    if is_password:
        raise PermissionError("Password fields are not filled by Jarvis. Take over the visible app to enter credentials.")
    if not control.is_editable():
        raise PermissionError(f"The selected {label} is read-only.")
    try:
        control.get_value()
    except Exception as exc:
        raise RuntimeError(f"Jarvis could not verify this {label}; nothing was changed.") from exc
    try:
        control.set_edit_text(value)
        verified = control.get_value() == value
    except Exception as exc:
        raise RuntimeError(
            f"Text entry may be incomplete in the {label}; inspect the visible app before retrying."
        ) from exc
    if not verified:
        raise RuntimeError(
            f"The {label} changed but its value did not match exactly; inspect the visible app before retrying."
        )
    return {"characters": len(value), "verified": True}


def set_form_control_value(control: Any, control_type: str, value: str) -> dict[str, Any]:
    if control_type == "checkbox":
        desired = {"unchecked": 0, "checked": 1}.get(value.casefold())
        if desired is None:
            raise ValueError("Checkbox value must be 'checked' or 'unchecked'.")
        current = int(control.get_toggle_state())
        if current not in {0, 1}:
            raise ValueError("Indeterminate checkbox state cannot be changed safely.")
        changed = current != desired
        if changed:
            control.toggle()
        verified = int(control.get_toggle_state()) == desired
        if not verified:
            raise RuntimeError("Checkbox state did not match the requested value; inspect the app before retrying.")
        return {"changed": changed, "verified": True}

    if control_type == "dropdown":
        options = [str(option).strip() for option in control.texts()]
        matches = [option for option in options if option.casefold() == value.strip().casefold()]
        if len(matches) != 1:
            raise LookupError(f"Expected one exact dropdown option named {value!r}; found {len(matches)}.")
        current = control.selected_text()
        changed = str(current or "").strip().casefold() != matches[0].casefold()
        if changed:
            control.select(matches[0])
        selected = str(control.selected_text() or "").strip()
        verified = selected.casefold() == matches[0].casefold()
        if not verified:
            raise RuntimeError("Dropdown selection did not match the requested option; inspect the app before retrying.")
        return {"changed": changed, "verified": True}

    raise ValueError(f"Unsupported UI control type: {control_type}")
