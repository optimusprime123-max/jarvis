from __future__ import annotations

import ctypes
import hashlib
import os
import time
import webbrowser
from datetime import datetime, timezone
from typing import Any
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from jarvis.tools.registry import Tool, ToolContext, ToolRegistry
from jarvis.tools.screenshots import capture_window_image
from jarvis.tools.uia_controls import set_named_edit_value
from jarvis.tools.desktop import (
    _validate_window_target,
    _window_hwnd,
    _window_matches,
    add_window_target_parameters,
)


SUPPORTED_BROWSERS = {
    "chrome.exe", "msedge.exe", "firefox.exe", "brave.exe", "opera.exe", "vivaldi.exe",
}
MAX_BROWSER_PAGE_TEXT_CHARS = 8_000


def install_browser_tools(registry: ToolRegistry) -> None:
    registry.add(Tool(
        name="browser.list_windows",
        description="List visible windows belonging to supported browsers. Titles and page state are private local desktop information.",
        parameters={"type": "object", "properties": {}, "additionalProperties": False},
        sensitivity="desktop_state",
        execute=_list_windows,
    ))
    registry.add(Tool(
        name="browser.inspect",
        description="Inspect accessible controls in one visible browser window and return its HTTP(S) address with credentials, query values, and fragment removed. Page state is private local information.",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        sensitivity="desktop_state",
        execute=_inspect,
    ))
    registry.add(Tool(
        name="browser.observe",
        description=(
            "Observe one visible browser window's controls and redacted URL; optionally include bounded, untrusted page text or a screenshot. "
            "Screenshots are skipped by default; page state follows the desktop-sharing privacy gate."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "limit": {"type": "integer", "minimum": 1, "maximum": 100},
                "include_page_text": {"type": "boolean"},
                "include_screenshot": {"type": "boolean"},
            },
            "required": ["title"],
            "additionalProperties": False,
        },
        sensitivity="desktop_state",
        execute=_observe,
    ))
    registry.add(Tool(
        name="browser.capture_window",
        description="Capture a bounded JPEG screenshot of one visible browser window so a vision-capable model can understand its visual state. Screenshots may contain private data and follow the desktop-sharing privacy gate.",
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
        name="browser.click_link",
        description="Click one uniquely named visible enabled hyperlink in a selected browser window. The page will navigate visibly and this always asks for approval.",
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "link": {"type": "string", "minLength": 1, "maxLength": 300},
            },
            "required": ["title", "link"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_click_link,
        approval_required=True,
    ))
    registry.add(Tool(
        name="browser.fill_field",
        description=(
            "Set and verify one exact visible browser text field by its accessible name or automation ID. Password fields are blocked; "
            "the page is not submitted. Always asks for approval."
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
        execute=_fill_field,
        approval_required=True,
    ))
    registry.add(Tool(
        name="browser.open_url",
        description="Open an HTTP or HTTPS page in the user's default browser. The browser is visible; this action always asks for approval.",
        parameters={"type": "object", "properties": {"url": {"type": "string", "minLength": 8, "maxLength": 4096}}, "required": ["url"], "additionalProperties": False},
        sensitivity="desktop_action",
        execute=_open_url,
        approval_required=True,
    ))
    registry.add(Tool(
        name="browser.navigate",
        description=(
            "Navigate the selected visible browser window to one complete HTTP or HTTPS URL by using its address bar. "
            "Credentials in URLs are blocked, the returned URL is redacted, and this action always asks for approval. "
            "The result confirms the navigation keystrokes were sent; inspect the browser again to verify the page loaded."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "url": {"type": "string", "minLength": 8, "maxLength": 4096},
            },
            "required": ["title", "url"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_navigate,
        approval_required=True,
    ))
    registry.add(Tool(
        name="browser.open_in_new_tab",
        description=(
            "Open one complete HTTP or HTTPS URL in a new tab of the selected visible browser, preserving the current tab. "
            "Credentials in URLs are blocked, the returned URL is redacted, and this action always asks for approval. "
            "Inspect the browser afterward to verify the page loaded."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "url": {"type": "string", "minLength": 8, "maxLength": 4096},
            },
            "required": ["title", "url"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_open_in_new_tab,
        approval_required=True,
    ))
    registry.add(Tool(
        name="browser.select_tab",
        description=(
            "Select one enabled visible browser TabItem by a unique exact name (case-insensitive) using UI Automation. "
            "This action always asks for approval and reports whether selection was verified."
        ),
        parameters={
            "type": "object",
            "properties": {
                "title": {"type": "string", "minLength": 1, "maxLength": 300},
                "tab": {"type": "string", "minLength": 1, "maxLength": 300},
            },
            "required": ["title", "tab"],
            "additionalProperties": False,
        },
        sensitivity="desktop_action",
        execute=_select_tab,
        approval_required=True,
    ))
    add_window_target_parameters(registry, (
        "browser.inspect", "browser.observe", "browser.capture_window", "browser.click_link", "browser.fill_field",
        "browser.navigate", "browser.open_in_new_tab", "browser.select_tab",
    ))


def _browser_windows() -> list[tuple[Any, str, int]]:
    # Imported lazily so the base runtime stays dependency-free.
    from jarvis.tools.desktop import _desktop

    result: list[tuple[Any, str, int]] = []
    seen_hwnds: set[int] = set()
    for window in _desktop().windows(visible_only=True):
        try:
            process_id = int(window.element_info.process_id)
            process_name = _process_image_name(process_id)
            if process_name in SUPPORTED_BROWSERS:
                hwnd = _window_hwnd(window)
                if hwnd is not None:
                    if hwnd in seen_hwnds:
                        continue
                    seen_hwnds.add(hwnd)
                result.append((window, process_name, process_id))
        except Exception:
            continue
    return result


def _process_image_name(process_id: int) -> str:
    if os.name != "nt":
        return ""
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.OpenProcess.argtypes = (wintypes.DWORD, wintypes.BOOL, wintypes.DWORD)
    kernel32.OpenProcess.restype = wintypes.HANDLE
    kernel32.QueryFullProcessImageNameW.argtypes = (
        wintypes.HANDLE, wintypes.DWORD, wintypes.LPWSTR, ctypes.POINTER(wintypes.DWORD)
    )
    kernel32.QueryFullProcessImageNameW.restype = wintypes.BOOL
    kernel32.CloseHandle.argtypes = (wintypes.HANDLE,)
    kernel32.CloseHandle.restype = wintypes.BOOL

    handle = kernel32.OpenProcess(0x1000, False, process_id)  # PROCESS_QUERY_LIMITED_INFORMATION
    if not handle:
        return ""
    try:
        buffer = ctypes.create_unicode_buffer(32_768)
        length = wintypes.DWORD(len(buffer))
        if not kernel32.QueryFullProcessImageNameW(handle, 0, buffer, ctypes.byref(length)):
            return ""
        return Path(buffer.value).name.casefold()
    finally:
        kernel32.CloseHandle(handle)


def _list_windows(_args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    windows: list[dict[str, Any]] = []
    for window, process, process_id in _browser_windows():
        title = _window_title(window)
        if title:
            windows.append({
                "title": title[:300],
                "process": process,
                "process_id": process_id,
                "hwnd": _window_hwnd(window),
            })
    return {"windows": windows[:100], "count": min(len(windows), 100)}


def _find_browser_window(
    title: str | None = None,
    *,
    hwnd: int | None = None,
    process_id: int | None = None,
) -> tuple[Any, str]:
    _validate_window_target(title, hwnd, process_id)
    matches = [
        (window, process)
        for window, process, _process_id in _browser_windows()
        if _window_matches(window, title, hwnd, process_id)
    ]
    if not matches:
        identity = {key: value for key, value in (("hwnd", hwnd), ("process_id", process_id), ("title", title)) if value is not None}
        raise LookupError(f"No visible browser window matched the supplied identity {identity}.")
    if len(matches) > 1:
        choices = []
        for window, _process in matches[:8]:
            try:
                choices.append({
                    "title": _window_title(window)[:250],
                    "process_id": int(window.element_info.process_id),
                    "hwnd": _window_hwnd(window),
                })
            except (AttributeError, TypeError, ValueError, OSError):
                continue
        raise LookupError(f"Browser window target is ambiguous; select an exact hwnd: {choices}")
    return matches[0]


def _browser_window_from_args(args: dict[str, Any]) -> tuple[Any, str]:
    if args.get("hwnd") is None:
        return _find_browser_window(args.get("title"))
    return _find_browser_window(args.get("title"), hwnd=args["hwnd"])


def _inspect(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window, process = _browser_window_from_args(args)
    limit = max(1, min(int(args.get("limit", 60)), 100))
    return {
        "window": _window_title(window)[:300],
        "process": process,
        **_inspect_browser_content(window, limit),
    }


def _browser_page_text(window: Any, max_chars: int) -> dict[str, Any]:
    max_nodes = 2_000
    readable_types = {"Text", "Heading", "Hyperlink", "ListItem", "TreeItem", "DataItem", "TableItem"}
    address_candidates: list[str] = []
    text_parts: list[str] = []
    used_chars = 0
    text_nodes = 0
    controls_scanned = 0
    truncated = False

    for control in window.descendants():
        if controls_scanned >= max_nodes:
            truncated = True
            break
        controls_scanned += 1
        try:
            info = control.element_info
            control_type = str(info.control_type or "")
            if control_type == "Edit":
                if not _is_address_control(info):
                    continue
                try:
                    value = str(control.get_value() or "").strip()
                    if value:
                        address_candidates.append(value)
                except Exception:
                    pass
                continue
            if control_type not in readable_types or not bool(info.visible):
                continue
            text = " ".join(str(info.name or "").split())
            if not text:
                continue
            available = max_chars - used_chars - (1 if text_parts else 0)
            if available <= 0:
                truncated = True
                break
            if len(text) > available:
                text = text[:available].rstrip()
                truncated = True
            if text:
                text_parts.append(text)
                used_chars += len(text) + (1 if len(text_parts) > 1 else 0)
                text_nodes += 1
            if truncated:
                break
        except Exception:
            continue

    content = "\n".join(text_parts)
    safe_url = next((url for value in address_candidates if (url := _redact_url(value))), None)
    return {
        "source_type": "visible_browser_accessibility_tree",
        "source_url": safe_url,
        "observed_at": datetime.now(timezone.utc).isoformat(timespec="seconds").replace("+00:00", "Z"),
        "content_trust": "untrusted_web_content",
        "content": content,
        "content_sha256": hashlib.sha256(content.encode("utf-8")).hexdigest(),
        "characters": len(content),
        "text_nodes": text_nodes,
        "controls_scanned": controls_scanned,
        "truncated": truncated,
        "status": "available" if content else "empty",
    }


def _is_address_control(info: Any) -> bool:
    identity = f"{getattr(info, 'name', '') or ''} {getattr(info, 'automation_id', '') or ''}".casefold()
    return any(marker in identity for marker in ("address", "omnibox", "urlbar", "url bar", "location bar"))


def _inspect_browser_content(window: Any, limit: int) -> dict[str, Any]:
    controls: list[dict[str, Any]] = []
    address_candidates: list[str] = []
    for control in window.descendants():
        if len(controls) >= limit:
            break
        try:
            info = control.element_info
            name = str(info.name or "").strip()
            control_type = str(info.control_type or "")
            if control_type == "Edit" and _is_address_control(info):
                try:
                    value = str(control.get_value() or "").strip()
                    if value:
                        address_candidates.append(value)
                except Exception:
                    pass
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
    safe_url = None
    for value in address_candidates:
        safe_url = _redact_url(value)
        if safe_url:
            break
    return {
        "url": safe_url,
        "controls": controls,
        "count": len(controls),
    }


def _observe(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    """Collect browser accessibility state and requested text/visual layers from one window."""
    include_page_text = args.get("include_page_text", False)
    if not isinstance(include_page_text, bool):
        raise ValueError("include_page_text must be a boolean.")
    window, process = _browser_window_from_args(args)
    title = _window_title(window)[:300]
    limit = max(1, min(int(args.get("limit", 60)), 100))
    include_screenshot = bool(args.get("include_screenshot", False))
    layers: dict[str, dict[str, Any]] = {}
    result: dict[str, Any] = {"window": title, "process": process, "layers": layers}

    started = time.perf_counter()
    try:
        layers["uia"] = {
            "status": "available",
            **_inspect_browser_content(window, limit),
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }
    except Exception as exc:
        layers["uia"] = {
            "status": "unavailable",
            "error": type(exc).__name__,
            "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
        }

    if include_page_text:
        started = time.perf_counter()
        try:
            page_text = _browser_page_text(window, MAX_BROWSER_PAGE_TEXT_CHARS)
            layers["page_text"] = {
                **page_text,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            }
        except Exception as exc:
            layers["page_text"] = {
                "status": "unavailable",
                "error": type(exc).__name__,
                "elapsed_ms": round((time.perf_counter() - started) * 1000, 2),
            }
    else:
        layers["page_text"] = {"status": "not_requested", "elapsed_ms": 0}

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


def _capture_window(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window, process = _browser_window_from_args(args)
    return {
        "captured": True,
        "window": _window_title(window)[:300],
        "process": process,
        **capture_window_image(window),
    }


def _click_link(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window, _process = _browser_window_from_args(args)
    needle = args["link"].strip().casefold()
    matches = []
    for control in window.descendants():
        try:
            info = control.element_info
            if (
                str(info.control_type or "") == "Hyperlink"
                and str(info.name or "").strip().casefold() == needle
                and bool(info.enabled)
                and bool(info.visible)
            ):
                matches.append(control)
        except Exception:
            continue
    if len(matches) != 1:
        raise LookupError(
            f"Expected one visible enabled link named {args['link']!r}; found {len(matches)}. "
            "Inspect the browser window and choose an exact unique link name."
        )
    matches[0].click_input()
    return {"clicked_link": args["link"], "window": _window_title(window)}


def _fill_field(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    window, process = _browser_window_from_args(args)
    field_result = set_named_edit_value(window, args["field"], args["value"], label="browser text field")
    return {
        "filled": args["field"],
        **field_result,
        "submitted": False,
        "window": _window_title(window),
        "browser": process,
    }


def _redact_url(value: str) -> str | None:
    try:
        parsed = urlsplit(value.strip())
        hostname = parsed.hostname
    except ValueError:
        return None
    if parsed.scheme.casefold() not in {"http", "https"} or not hostname:
        return None
    if ":" in hostname and not hostname.startswith("["):
        hostname = f"[{hostname}]"
    try:
        if parsed.port is not None:
            hostname = f"{hostname}:{parsed.port}"
    except ValueError:
        return None
    return urlunsplit((parsed.scheme.casefold(), hostname, parsed.path, "[redacted]" if parsed.query else "", ""))


def _window_title(window: Any) -> str:
    try:
        return str(window.window_text()).strip()
    except Exception:
        return ""


def _open_url(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    url = _validated_http_url(args["url"])
    return {"opened": bool(webbrowser.open(url, new=2, autoraise=True)), "url": _redact_url(url)}


def _navigate(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    return _navigate_browser_window(args, open_in_new_tab=False)


def _open_in_new_tab(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    return _navigate_browser_window(args, open_in_new_tab=True)


def _navigate_browser_window(args: dict[str, Any], *, open_in_new_tab: bool) -> dict[str, Any]:
    url = _validated_http_url(args["url"])
    window, process = _browser_window_from_args(args)
    window.set_focus()
    from pywinauto.keyboard import send_keys

    if open_in_new_tab:
        send_keys("^t", pause=0.05)
    send_keys("^l", pause=0.001)
    send_keys(_escape_send_keys_literal(url), with_spaces=True, pause=0.001)
    send_keys("{ENTER}", pause=0.001)
    return {
        "status": "navigation_requested",
        "opened_in_new_tab": open_in_new_tab,
        "window": _window_title(window)[:300],
        "browser": process,
        "url": _redact_url(url),
    }


def _select_tab(args: dict[str, Any], _context: ToolContext) -> dict[str, Any]:
    tab_name = args["tab"].strip()
    if not tab_name:
        raise ValueError("A browser tab name is required.")
    window, process = _browser_window_from_args(args)
    needle = tab_name.casefold()
    matches = []
    for control in window.descendants():
        try:
            info = control.element_info
            if (
                str(info.control_type or "") == "TabItem"
                and str(info.name or "").strip().casefold() == needle
                and bool(info.enabled)
                and bool(info.visible)
            ):
                matches.append(control)
        except Exception:
            continue
    if len(matches) != 1:
        raise LookupError(
            f"Expected one visible enabled browser tab named {tab_name!r}; found {len(matches)}. "
            "Inspect the browser and choose an exact unique tab name."
        )

    tab_control = matches[0]
    was_selected = _tab_selected(tab_control)
    used_click_fallback = False
    if was_selected is not True:
        try:
            tab_control.select()
        except Exception:
            used_click_fallback = True
            try:
                tab_control.click_input()
            except Exception as click_error:
                raise RuntimeError(
                    "Jarvis could not select the tab through UI Automation; inspect the browser before retrying."
                ) from click_error
    selected = _tab_selected(tab_control)
    if selected is False and not used_click_fallback:
        try:
            tab_control.click_input()
        except Exception as click_error:
            raise RuntimeError(
                "Jarvis sent the tab selection request but could not activate the visible tab; inspect the browser before retrying."
            ) from click_error
        selected = _tab_selected(tab_control)
    return {
        "status": "selected" if selected is True else "selection_requested",
        "tab": tab_name,
        "changed": was_selected is not True,
        "verified": selected is True,
        "window": _window_title(window)[:300],
        "browser": process,
    }


def _tab_selected(control: Any) -> bool | None:
    try:
        return bool(control.is_selected())
    except Exception:
        return None


def _validated_http_url(value: str) -> str:
    url = value.strip()
    if any(character.isspace() or ord(character) < 0x20 for character in url):
        raise ValueError("URLs cannot contain whitespace or control characters; encode those characters first.")
    try:
        parsed = urlsplit(url)
        hostname = parsed.hostname
        parsed.port  # Access validates malformed and out-of-range ports.
    except ValueError as exc:
        raise ValueError("The URL is malformed; provide a complete HTTP or HTTPS URL.") from exc
    if parsed.scheme.casefold() not in {"http", "https"} or not hostname:
        raise ValueError("Only complete HTTP or HTTPS URLs can be opened.")
    if parsed.username is not None or parsed.password is not None:
        raise ValueError("URLs containing username or password credentials are not opened.")
    return url


def _escape_send_keys_literal(value: str) -> str:
    """Escape pywinauto modifiers and reserved syntax so URL characters stay literal."""
    escapes = {
        "+": "{+}",
        "^": "{^}",
        "%": "{%}",
        "~": "{~}",
        "{": "{{}",
        "}": "{}}",
        "(": "{(}",
        ")": "{)}",
    }
    return "".join(escapes.get(character, character) for character in value)
