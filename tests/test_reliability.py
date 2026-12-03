from __future__ import annotations

import errno
import base64
import hashlib
import sqlite3
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
import zlib
import zipfile
from concurrent.futures import ThreadPoolExecutor
from contextlib import redirect_stderr, redirect_stdout
from datetime import datetime, timedelta, timezone
from io import StringIO
from pathlib import Path
from types import ModuleType, SimpleNamespace
from typing import Any
from unittest.mock import Mock, call, patch

from jarvis.agent import (
    MAX_TOOL_FAILURE_NO_ACTION_TURNS,
    MissionRunner,
    MissionResult,
    _tool_failure_kind,
    build_system_prompt,
)
import jarvis.cli as cli_module
from jarvis.cli import _approval_prompt, main
from jarvis.config import (
    CONFIG_SCHEMA_VERSION,
    DEFAULT_CONTEXT_WINDOW_TOKENS,
    DEFAULT_MAX_MISSION_MODEL_REQUESTS,
    DEFAULT_MAX_MISSION_MODEL_TOKENS,
    DEFAULT_MAX_MODEL_OUTPUT_TOKENS,
    DEFAULT_MAX_TOOL_ROUNDS,
    ConfigError,
    ProviderSettings,
    Settings,
    initialize_config,
    load_settings,
)
from jarvis.context import ContextBudgetError, ContextWindowManager, estimate_input_tokens
from jarvis.models.base import (
    ModelError,
    ModelRequest,
    ModelResponse,
    ProviderCapabilities,
    ToolCall,
    complete_provider,
    provider_capabilities,
)
from jarvis.models.http import MAX_PROVIDER_JSON_BYTES, post_json
from jarvis.models.anthropic import AnthropicProvider, _anthropic_messages
from jarvis.models.gemini import GeminiProvider, _gemini_body
from jarvis.models.openai import OpenAIChatProvider, OpenAIResponsesProvider, _chat_messages, _responses_input
from jarvis.models.opencode import OpenCodeProvider
from jarvis.models.ollama import OllamaProvider
from jarvis.privacy import MissionPrivacy, PrivacyError
from jarvis.storage import ModelBudgetExceeded, SCHEMA_VERSION, StateStore, StorageError
from jarvis.tools import desktop as desktop_tools
from jarvis.tools import browser as browser_tools
from jarvis.tools import agents as agent_tools
from jarvis.tools import agent_workspace as workspace_tools
from jarvis.tools import files as file_tools
from jarvis.tools.missions import install_mission_tools
from jarvis.tools.memory import install_memory_tools
from jarvis.tools.files import FilePolicyError, extract_text, index_roots, install_file_tools, resolve_granted_path
from jarvis.tools.registry import Tool, ToolContext, ToolError, ToolRegistry
from jarvis.tools.system import MAX_COMMAND_OUTPUT_BYTES, _run_command


def make_settings(
    data_dir: Path,
    roots: tuple[Path, ...],
    *,
    max_mission_model_tokens: int = DEFAULT_MAX_MISSION_MODEL_TOKENS,
    max_mission_model_requests: int = DEFAULT_MAX_MISSION_MODEL_REQUESTS,
    max_model_output_tokens: int = DEFAULT_MAX_MODEL_OUTPUT_TOKENS,
) -> Settings:
    data_dir.mkdir(parents=True, exist_ok=True)
    return Settings(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        allowed_roots=roots,
        skills_roots=(),
        excluded_directories=("node_modules", "__pycache__"),
        max_index_file_bytes=2_000_000,
        max_read_bytes=1_000_000,
        max_tool_rounds=12,
        providers={},
        default_provider="local",
        max_mission_model_tokens=max_mission_model_tokens,
        max_mission_model_requests=max_mission_model_requests,
        max_model_output_tokens=max_model_output_tokens,
    )


def record_test_tool_evidence(
    store: StateStore,
    mission_id: str,
    *,
    tool_name: str = "test.verify",
    call_id: str = "test-evidence-call",
    content: str = "{\"verified\":true}",
) -> int:
    completion_event_id = store.add_event(mission_id, "tool_completed", {
        "tool": tool_name, "call_id": call_id, "result_type": "dict",
    })
    messages = store.load_mission(mission_id)["messages"]
    messages.extend([
        {"role": "assistant", "content": None, "tool_calls": [{
            "id": call_id, "type": "function",
            "function": {"name": tool_name, "arguments": "{}"},
        }]},
        {"role": "tool", "tool_call_id": call_id, "name": tool_name, "content": content},
    ])
    return store.record_tool_result(mission_id, tool_name, call_id, completion_event_id, messages)


class QueueProvider:
    def __init__(self, *responses: ModelResponse):
        self.responses = list(responses)
        self.requests: list[ModelRequest] = []

    def complete(self, request: ModelRequest) -> ModelResponse:
        self.requests.append(request)
        if not self.responses:
            raise AssertionError("Unexpected model request")
        return self.responses.pop(0)


class PrivacyAndToolTests(unittest.TestCase):
    def test_memory_retrieval_records_only_ids_and_revisions_under_the_memory_grant(self) -> None:
        registry = ToolRegistry()
        install_memory_tools(registry)
        private = MissionPrivacy("local")
        self.assertEqual(registry.schemas(private), [])

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                memory_id = store.add_user_memory("Private preference", "Keep this content private", ["private-tag"])
                mission_id = store.create_mission("Use saved context", "local", {"locality": "local"}, [])
                context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("local", memory_access_approved=True),
                    mission_id,
                )
                with self.assertRaises(PrivacyError):
                    registry.execute(
                        "memory.search", {"query": "content"},
                        ToolContext(settings, store, private, mission_id), lambda *_: False,
                    )

                result = registry.execute(
                    "memory.search", {"query": "content"}, context,
                    lambda *_: self.fail("memory retrieval needs no approval"),
                )
                self.assertEqual(result["memories"][0]["memory_id"], memory_id)
                events = store.list_mission_events(mission_id, 20)
                access = next(event for event in events if event["kind"] == "memory_context_accessed")
                self.assertEqual(access["details"], {
                    "tool": "memory.search",
                    "memory_refs": [{"memory_id": memory_id, "revision": 1}],
                })
                serialized = json.dumps(access, ensure_ascii=False)
                self.assertNotIn("content", serialized)
                self.assertNotIn("Keep this content private", serialized)

    def test_durable_mission_plan_tools_follow_privacy_and_schedule_requires_approval(self) -> None:
        registry = ToolRegistry()
        install_mission_tools(registry)
        local = MissionPrivacy("local")
        prompt_only = MissionPrivacy("online", prompt_approved_for_cloud=True)
        unapproved_online = MissionPrivacy("online")
        names = {item["function"]["name"] for item in registry.schemas(local)}
        self.assertEqual(names, {"mission.get_plan", "mission.set_plan", "mission.update_step", "mission.schedule_resume", "mission.cancel_schedule"})
        self.assertEqual(
            {item["function"]["name"] for item in registry.schemas(prompt_only)},
            names,
        )
        self.assertEqual(registry.schemas(unapproved_online), [])
        self.assertTrue(registry.get("mission.schedule_resume").approval_required)
        self.assertTrue(all(not registry.get(name).approval_required for name in names - {"mission.schedule_resume"}))

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("plan work", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, local, mission_id)
                self.assertEqual(
                    registry.execute("mission.get_plan", {}, context, lambda *_: self.fail("unexpected approval"))["revision"],
                    0,
                )
                plan = registry.execute(
                    "mission.set_plan",
                    {"expected_revision": 0, "steps": [
                        {"id": "inspect", "title": "Inspect", "success_condition": "Findings are recorded"},
                        {"id": "report", "title": "Write report", "success_condition": "Report is saved", "depends_on": ["inspect"]},
                    ]},
                    context,
                    lambda *_: self.fail("unexpected approval"),
                )
                self.assertEqual(plan["revision"], 1)
                updated = registry.execute(
                    "mission.update_step",
                    {"expected_revision": 1, "step_id": "inspect", "status": "active"},
                    context,
                    lambda *_: self.fail("unexpected approval"),
                )
                self.assertEqual(updated["steps"][0]["status"], "active")
                with self.assertRaisesRegex(StorageError, "until its dependencies succeed"):
                    registry.execute(
                        "mission.update_step",
                        {"expected_revision": 1, "step_id": "report", "status": "active"},
                        context,
                        lambda *_: self.fail("unexpected approval"),
                    )
                evidence_id = record_test_tool_evidence(store, mission_id, call_id="inspect-evidence")
                registry.execute(
                    "mission.update_step",
                    {
                        "expected_revision": 1, "step_id": "inspect", "status": "succeeded",
                        "note": "Verified", "evidence_event_ids": [evidence_id],
                    },
                    context,
                    lambda *_: self.fail("unexpected approval"),
                )
                ready = registry.execute(
                    "mission.update_step",
                    {"expected_revision": 1, "step_id": "report", "status": "active"},
                    context,
                    lambda *_: self.fail("unexpected approval"),
                )
                self.assertEqual(ready["steps"][1]["status"], "active")
                due_at = (datetime.now(timezone.utc) + timedelta(minutes=5)).isoformat()
                scheduled = registry.execute(
                    "mission.schedule_resume",
                    {"due_at": due_at, "instruction": "Continue after the review window"},
                    context,
                    lambda *_: True,
                )
                self.assertEqual(scheduled["status"], "pending")
                cancelled = registry.execute(
                    "mission.cancel_schedule",
                    {"schedule_id": scheduled["id"]},
                    context,
                    lambda *_: self.fail("unexpected approval"),
                )
                self.assertTrue(cancelled["cancelled"])
                online_context = ToolContext(settings, store, unapproved_online, mission_id)
                with self.assertRaises(PrivacyError):
                    registry.execute("mission.schedule_resume", {"due_at": due_at, "instruction": "Resume"}, online_context, lambda *_: False)
                online_mission_id = store.create_mission(
                    "online mission", "openai", {"locality": "online", "prompt_approved_for_cloud": True}, [],
                )
                approved_online = ToolContext(settings, store, prompt_only, online_mission_id)
                online_schedule = registry.execute(
                    "mission.schedule_resume",
                    {"due_at": due_at, "instruction": "Review the online task again"},
                    approved_online,
                    lambda *_: True,
                )
                self.assertEqual(online_schedule["status"], "pending")
                self.assertTrue(registry.execute(
                    "mission.cancel_schedule", {"schedule_id": online_schedule["id"]}, approved_online,
                    lambda *_: self.fail("unexpected approval"),
                )["cancelled"])

    def test_desktop_scroll_and_drag_tools_are_approval_gated(self) -> None:
        registry = ToolRegistry()
        desktop_tools.install_desktop_tools(registry)
        self.assertTrue(registry.get("desktop.scroll").approval_required)
        self.assertTrue(registry.get("desktop.drag").approval_required)
        self.assertTrue(registry.get("desktop.set_text_field").approval_required)
        self.assertTrue(registry.get("desktop.set_form_control").approval_required)
        browser_tools.install_browser_tools(registry)
        self.assertTrue(registry.get("browser.click_link").approval_required)
        self.assertTrue(registry.get("browser.fill_field").approval_required)
        self.assertTrue(registry.get("browser.navigate").approval_required)
        self.assertTrue(registry.get("browser.open_in_new_tab").approval_required)
        self.assertTrue(registry.get("browser.select_tab").approval_required)

    def test_desktop_window_target_can_use_exact_handle_and_process_guard(self) -> None:
        first = SimpleNamespace(
            handle=101,
            element_info=SimpleNamespace(process_id=10, class_name="Notepad"),
            window_text=lambda: "Untitled - Notepad",
        )
        second = SimpleNamespace(
            handle=202,
            element_info=SimpleNamespace(process_id=20, class_name="Notepad"),
            window_text=lambda: "Untitled - Notepad",
            descendants=lambda: [],
        )
        alias = SimpleNamespace(
            handle=101,
            element_info=SimpleNamespace(process_id=10, class_name="Notepad"),
            window_text=lambda: "Duplicate UIA wrapper - Notepad",
        )
        desktop = SimpleNamespace(windows=lambda visible_only: [first, alias, second])
        with patch("jarvis.tools.desktop._desktop", return_value=desktop):
            with self.assertRaisesRegex(LookupError, "exact hwnd"):
                desktop_tools._find_window("Notepad")
            self.assertIs(desktop_tools._find_window(hwnd=202, process_id=20), second)
            self.assertIs(desktop_tools._find_window("stale title", hwnd=202, process_id=20), second)
            self.assertIs(desktop_tools._find_window(process_id=10), first)
            with self.assertRaisesRegex(LookupError, "No visible window"):
                desktop_tools._find_window(hwnd=202, process_id=10)
            with self.assertRaisesRegex(ValueError, "Provide hwnd"):
                desktop_tools._find_window()
            listed = desktop_tools._list_windows({}, None)
            self.assertEqual(
                [(row["hwnd"], row["process_id"]) for row in listed["windows"]],
                [(101, 10), (202, 20)],
            )

            with patch("jarvis.tools.desktop._find_window", return_value=second) as find:
                desktop_tools._inspect_window({"hwnd": 202}, None)
            find.assert_called_once_with(None, hwnd=202)

        registry = ToolRegistry()
        desktop_tools.install_desktop_tools(registry)
        target_schema = registry.get("desktop.observe_window").parameters
        self.assertIn("hwnd", target_schema["properties"])
        self.assertNotIn("title", target_schema.get("required", []))

    def test_desktop_shortcuts_use_pywinauto_modifier_syntax(self) -> None:
        window = SimpleNamespace(window_text=lambda: "Editor", set_focus=Mock())
        keyboard = ModuleType("pywinauto.keyboard")
        keyboard.send_keys = Mock()
        pywinauto = ModuleType("pywinauto")
        with patch("jarvis.tools.desktop._find_window", return_value=window), patch.dict(
            sys.modules,
            {"pywinauto": pywinauto, "pywinauto.keyboard": keyboard},
        ):
            desktop_tools._press_keys({"title": "Editor", "keys": "CTRL+S"}, None)
            desktop_tools._press_keys({"title": "Editor", "keys": "CTRL+SHIFT+A"}, None)
            desktop_tools._press_keys({"title": "Editor", "keys": "CTRL+ENTER"}, None)

        self.assertEqual(
            [call.args[0] for call in keyboard.send_keys.call_args_list],
            ["^s", "^+a", "^{ENTER}"],
        )

    def test_browser_window_target_can_use_exact_handle_and_process_guard(self) -> None:
        first = SimpleNamespace(
            handle=101,
            element_info=SimpleNamespace(process_id=10),
            window_text=lambda: "Project - Browser",
        )
        second = SimpleNamespace(
            handle=202,
            element_info=SimpleNamespace(process_id=20),
            window_text=lambda: "Project - Browser",
        )
        with patch(
            "jarvis.tools.browser._browser_windows",
            return_value=[(first, "chrome.exe", 10), (second, "msedge.exe", 20)],
        ):
            with self.assertRaisesRegex(LookupError, "exact hwnd"):
                browser_tools._find_browser_window("Project")
            selected, browser = browser_tools._find_browser_window(hwnd=202, process_id=20)
            stale_title_selected, _ = browser_tools._find_browser_window("stale title", hwnd=202, process_id=20)
        self.assertIs(selected, second)
        self.assertIs(stale_title_selected, second)
        self.assertEqual(browser, "msedge.exe")

        registry = ToolRegistry()
        browser_tools.install_browser_tools(registry)
        target_schema = registry.get("browser.observe").parameters
        self.assertIn("hwnd", target_schema["properties"])
        self.assertNotIn("title", target_schema.get("required", []))

    def test_online_tools_require_separate_sharing_grants(self) -> None:
        private_online = MissionPrivacy("online", prompt_approved_for_cloud=True)
        shared_online = MissionPrivacy(
            "online", prompt_approved_for_cloud=True, files_approved_for_cloud=True,
            desktop_approved_for_cloud=True,
        )
        self.assertFalse(private_online.permits_tool("local_file"))
        self.assertFalse(private_online.permits_tool("desktop_state"))
        self.assertFalse(private_online.permits_tool("local_execution"))
        self.assertTrue(shared_online.permits_tool("local_file"))
        self.assertTrue(shared_online.permits_tool("desktop_action"))
        self.assertFalse(MissionPrivacy("local").permits_tool("unknown_sensitive_class"))

        file_registry = ToolRegistry()
        install_file_tools(file_registry)
        self.assertEqual(file_registry.schemas(private_online), [])
        shared_file_tools = {item["function"]["name"] for item in file_registry.schemas(shared_online)}
        self.assertTrue({"files.list", "files.read", "files.copy", "files.move", "files.replace_text"}.issubset(shared_file_tools))

    def test_browser_state_remains_hidden_from_online_provider_without_desktop_sharing(self) -> None:
        registry = ToolRegistry()
        browser_tools.install_browser_tools(registry)
        prompt_only = MissionPrivacy("online", prompt_approved_for_cloud=True)
        shared = MissionPrivacy("online", prompt_approved_for_cloud=True, desktop_approved_for_cloud=True)
        self.assertEqual(registry.schemas(prompt_only), [])
        names = {item["function"]["name"] for item in registry.schemas(shared)}
        self.assertIn("browser.list_windows", names)
        self.assertIn("browser.inspect", names)
        self.assertIn("browser.observe", names)
        self.assertIn("browser.capture_window", names)
        self.assertIn("browser.fill_field", names)
        self.assertIn("browser.navigate", names)
        self.assertIn("browser.open_in_new_tab", names)
        self.assertIn("browser.select_tab", names)

        desktop_registry = ToolRegistry()
        desktop_tools.install_desktop_tools(desktop_registry)
        self.assertEqual(desktop_registry.schemas(prompt_only), [])
        shared_desktop_names = {item["function"]["name"] for item in desktop_registry.schemas(shared)}
        self.assertIn("desktop.set_text_field", shared_desktop_names)
        self.assertIn("desktop.set_form_control", shared_desktop_names)
        self.assertIn("desktop.wait_for_control", shared_desktop_names)

    def test_browser_screenshot_capture_is_scaled_and_private_tool_is_gated(self) -> None:
        class FakeImage:
            size = (3_200, 2_400)
            mode = "RGB"

            def thumbnail(self, bounds: tuple[int, int]) -> None:
                scale = min(bounds[0] / self.size[0], bounds[1] / self.size[1], 1.0)
                self.size = (int(self.size[0] * scale), int(self.size[1] * scale))

            def save(self, buffer: Any, **_kwargs: Any) -> None:
                buffer.write(b"bounded-jpeg")

            def close(self) -> None:
                self.closed = True

        image = FakeImage()
        window = SimpleNamespace(
            window_text=lambda: "Private mail - Google Chrome",
            capture_as_image=lambda: image,
        )
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            result = browser_tools._capture_window({"title": "Private mail"}, None)

        self.assertEqual(result["width"], 1_600)
        self.assertEqual(result["height"], 1_200)
        self.assertEqual(result["mime_type"], "image/jpeg")
        self.assertEqual(result["_jarvis_image_attachment"]["data"], "Ym91bmRlZC1qcGVn")
        self.assertTrue(image.closed)

    def test_browser_observation_combines_redacted_uia_with_opt_in_screenshot(self) -> None:
        rect = SimpleNamespace(left=0, top=0, right=160, bottom=24)
        address = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Address and search bar", control_type="Edit", automation_id="addressEditBox",
                enabled=True, visible=True, rectangle=rect,
            ),
            get_value=lambda: "https://example.com/docs?token=private#section",
        )
        link = SimpleNamespace(element_info=SimpleNamespace(
            name="Project guide", control_type="Hyperlink", automation_id="guide-link",
            enabled=True, visible=True, rectangle=rect,
        ))
        window = SimpleNamespace(
            window_text=lambda: "Project guide - Google Chrome",
            descendants=lambda: [address, link],
        )
        registry = ToolRegistry()
        browser_tools.install_browser_tools(registry)
        tool = registry.get("browser.observe")
        self.assertIsNotNone(tool)
        self.assertFalse(tool.approval_required)
        private_online = MissionPrivacy("online", prompt_approved_for_cloud=True)
        shared_online = MissionPrivacy("online", prompt_approved_for_cloud=True, desktop_approved_for_cloud=True)
        self.assertNotIn("browser.observe", {row["function"]["name"] for row in registry.schemas(private_online)})
        self.assertIn("browser.observe", {row["function"]["name"] for row in registry.schemas(shared_online)})

        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")), patch(
            "jarvis.tools.browser.capture_window_image",
            return_value={"width": 40, "height": 30, "mime_type": "image/jpeg", "_jarvis_image_attachment": {"data": "aW1hZ2U="}},
        ) as capture:
            result = browser_tools._observe(
                {"title": "Project guide", "include_screenshot": True}, None,
            )

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["layers"]["uia"]["url"], "https://example.com/docs?[redacted]")
        self.assertEqual(result["layers"]["uia"]["controls"][1]["name"], "Project guide")
        self.assertEqual(result["layers"]["screenshot"]["status"], "available")
        self.assertTrue(result["captured"])
        self.assertIn("_jarvis_image_attachment", result)
        self.assertNotIn("private", str(result))
        capture.assert_called_once_with(window)

    def test_browser_observation_skips_screenshot_and_preserves_available_layer_on_failure(self) -> None:
        control = SimpleNamespace(element_info=SimpleNamespace(
            name="Continue", control_type="Button", automation_id="continue-button",
            enabled=True, visible=True,
            rectangle=SimpleNamespace(left=0, top=0, right=80, bottom=30),
        ))
        window = SimpleNamespace(window_text=lambda: "Account - Edge", descendants=lambda: [control])
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "msedge.exe")), patch(
            "jarvis.tools.browser.capture_window_image", side_effect=RuntimeError("private screenshot detail"),
        ) as capture:
            default_result = browser_tools._observe({"title": "Account"}, None)
            failed_capture = browser_tools._observe(
                {"title": "Account", "include_screenshot": True}, None,
            )
        self.assertEqual(default_result["layers"]["screenshot"]["status"], "not_requested")
        self.assertEqual(default_result["status"], "complete")
        self.assertEqual(failed_capture["status"], "partial")
        self.assertEqual(failed_capture["layers"]["uia"]["controls"][0]["name"], "Continue")
        self.assertEqual(failed_capture["layers"]["screenshot"]["error"], "RuntimeError")
        self.assertNotIn("private screenshot detail", str(failed_capture))
        capture.assert_called_once_with(window)

        broken_window = SimpleNamespace(
            window_text=lambda: "Account - Edge",
            descendants=Mock(side_effect=RuntimeError("private browser tree detail")),
        )
        with patch("jarvis.tools.browser._find_browser_window", return_value=(broken_window, "msedge.exe")), patch(
            "jarvis.tools.browser.capture_window_image",
            return_value={"width": 40, "height": 30, "mime_type": "image/jpeg", "_jarvis_image_attachment": {"data": "aW1hZ2U="}},
        ):
            screenshot_only = browser_tools._observe(
                {"title": "Account", "include_screenshot": True}, None,
            )
        self.assertEqual(screenshot_only["status"], "partial")
        self.assertEqual(screenshot_only["layers"]["uia"]["error"], "RuntimeError")
        self.assertEqual(screenshot_only["layers"]["screenshot"]["status"], "available")
        self.assertIn("_jarvis_image_attachment", screenshot_only)
        self.assertNotIn("private browser tree detail", str(screenshot_only))

    def test_browser_navigation_uses_visible_selected_window_and_escapes_url_literal(self) -> None:
        window = SimpleNamespace(window_text=lambda: "Docs - Chrome", set_focus=Mock())
        keyboard = ModuleType("pywinauto.keyboard")
        keyboard.send_keys = Mock()
        pywinauto = ModuleType("pywinauto")
        url = "https://example.com/a%20b?token=a+b&ratio=50%25#section"
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")) as find_window, patch.dict(
            sys.modules,
            {"pywinauto": pywinauto, "pywinauto.keyboard": keyboard},
        ):
            result = browser_tools._navigate({"title": "Docs", "url": url}, None)

        self.assertEqual(result["status"], "navigation_requested")
        self.assertEqual(result["browser"], "chrome.exe")
        self.assertEqual(result["url"], "https://example.com/a%20b?[redacted]")
        self.assertNotIn("token", str(result))
        find_window.assert_called_once_with("Docs")
        window.set_focus.assert_called_once_with()
        keyboard.send_keys.assert_has_calls([
            call("^l", pause=0.001),
            call("https://example.com/a{%}20b?token=a{+}b&ratio=50{%}25#section", with_spaces=True, pause=0.001),
            call("{ENTER}", pause=0.001),
        ])

    def test_browser_navigation_rejects_unsafe_or_malformed_urls_before_focusing_window(self) -> None:
        with patch("jarvis.tools.browser._find_browser_window") as find_window:
            for url in (
                "javascript:alert(1)",
                "https://user:password@example.com/path",
                "https://example.com:invalid/path",
                "https://example.com/path with spaces",
            ):
                with self.subTest(url=url), self.assertRaises(ValueError):
                    browser_tools._navigate({"title": "Docs", "url": url}, None)
                with self.subTest(open_in_new_tab=url), self.assertRaises(ValueError):
                    browser_tools._open_in_new_tab({"title": "Docs", "url": url}, None)
        find_window.assert_not_called()

    def test_browser_open_in_new_tab_preserves_selected_window_context(self) -> None:
        window = SimpleNamespace(window_text=lambda: "Existing work - Chrome", set_focus=Mock())
        keyboard = ModuleType("pywinauto.keyboard")
        keyboard.send_keys = Mock()
        pywinauto = ModuleType("pywinauto")
        url = "https://example.com/research?q=jarvis+assistant&ref=codex"
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")) as find_window, patch.dict(
            sys.modules,
            {"pywinauto": pywinauto, "pywinauto.keyboard": keyboard},
        ):
            result = browser_tools._open_in_new_tab({"title": "Existing work", "url": url}, None)

        self.assertEqual(result["status"], "navigation_requested")
        self.assertTrue(result["opened_in_new_tab"])
        self.assertEqual(result["url"], "https://example.com/research?[redacted]")
        self.assertNotIn("jarvis+assistant", str(result))
        find_window.assert_called_once_with("Existing work")
        window.set_focus.assert_called_once_with()
        keyboard.send_keys.assert_has_calls([
            call("^t", pause=0.05),
            call("^l", pause=0.001),
            call("https://example.com/research?q=jarvis{+}assistant&ref=codex", with_spaces=True, pause=0.001),
            call("{ENTER}", pause=0.001),
        ])

    def test_browser_tab_selection_requires_one_exact_visible_tab_and_verifies_selection(self) -> None:
        class FakeTab:
            def __init__(self, name: str, *, visible: bool = True):
                self.element_info = SimpleNamespace(
                    name=name, control_type="TabItem", enabled=True, visible=visible,
                )
                self.selected = False
                self.select_calls = 0

            def is_selected(self) -> bool:
                return self.selected

            def select(self) -> None:
                self.select_calls += 1
                self.selected = True

            def click_input(self) -> None:
                self.selected = True

        target = FakeTab("Research notes")
        hidden = FakeTab("Research notes", visible=False)
        window = SimpleNamespace(window_text=lambda: "Browser", descendants=lambda: [hidden, target])
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            result = browser_tools._select_tab({"title": "Browser", "tab": "research NOTES"}, None)
            unchanged = browser_tools._select_tab({"title": "Browser", "tab": "Research notes"}, None)
        self.assertEqual(result["status"], "selected")
        self.assertTrue(result["verified"])
        self.assertTrue(result["changed"])
        self.assertEqual(unchanged["status"], "selected")
        self.assertFalse(unchanged["changed"])
        self.assertEqual(target.select_calls, 1)

        duplicate_a = FakeTab("Shared title")
        duplicate_b = FakeTab("Shared title")
        ambiguous_window = SimpleNamespace(window_text=lambda: "Browser", descendants=lambda: [duplicate_a, duplicate_b])
        with patch("jarvis.tools.browser._find_browser_window", return_value=(ambiguous_window, "chrome.exe")):
            with self.assertRaisesRegex(LookupError, "found 2"):
                browser_tools._select_tab({"title": "Browser", "tab": "Shared title"}, None)
        self.assertEqual(duplicate_a.select_calls, 0)
        self.assertEqual(duplicate_b.select_calls, 0)

        uncertain = FakeTab("UIA fallback")
        uncertain.is_selected = Mock(side_effect=RuntimeError("selection pattern unavailable"))
        uncertain.select = Mock(side_effect=RuntimeError("selection operation unavailable"))
        uncertain.click_input = Mock()
        uncertain_window = SimpleNamespace(window_text=lambda: "Browser", descendants=lambda: [uncertain])
        with patch("jarvis.tools.browser._find_browser_window", return_value=(uncertain_window, "chrome.exe")):
            fallback = browser_tools._select_tab({"title": "Browser", "tab": "UIA fallback"}, None)
        self.assertEqual(fallback["status"], "selection_requested")
        self.assertFalse(fallback["verified"])
        uncertain.click_input.assert_called_once_with()

        no_op_select = FakeTab("Fallback after no-op")
        no_op_select.select = Mock()
        no_op_select.click_input = Mock(side_effect=lambda: setattr(no_op_select, "selected", True))
        no_op_window = SimpleNamespace(window_text=lambda: "Browser", descendants=lambda: [no_op_select])
        with patch("jarvis.tools.browser._find_browser_window", return_value=(no_op_window, "chrome.exe")):
            fallback_after_noop = browser_tools._select_tab(
                {"title": "Browser", "tab": "Fallback after no-op"}, None,
            )
        self.assertEqual(fallback_after_noop["status"], "selected")
        self.assertTrue(fallback_after_noop["verified"])
        no_op_select.select.assert_called_once_with()
        no_op_select.click_input.assert_called_once_with()

    def test_desktop_capture_covers_non_browser_windows_with_desktop_privacy_gate(self) -> None:
        class FakeImage:
            size = (800, 600)
            mode = "RGB"

            def thumbnail(self, _bounds: tuple[int, int]) -> None:
                return None

            def save(self, buffer: Any, **_kwargs: Any) -> None:
                buffer.write(b"desktop-window-jpeg")

            def close(self) -> None:
                self.closed = True

        image = FakeImage()
        window = SimpleNamespace(window_text=lambda: "Budget.xlsx - Excel", capture_as_image=lambda: image)
        registry = ToolRegistry()
        desktop_tools.install_desktop_tools(registry)
        tool = registry.get("desktop.capture_window")
        self.assertIsNotNone(tool)
        self.assertFalse(tool.approval_required)
        private_online = MissionPrivacy("online", prompt_approved_for_cloud=True)
        shared_online = MissionPrivacy("online", prompt_approved_for_cloud=True, desktop_approved_for_cloud=True)
        self.assertNotIn("desktop.capture_window", {row["function"]["name"] for row in registry.schemas(private_online)})
        self.assertIn("desktop.capture_window", {row["function"]["name"] for row in registry.schemas(shared_online)})

        with patch("jarvis.tools.desktop._find_window", return_value=window):
            result = desktop_tools._capture_window({"title": "Budget.xlsx"}, None)
        self.assertTrue(result["captured"])
        self.assertEqual(result["window"], "Budget.xlsx - Excel")
        self.assertEqual(result["_jarvis_image_attachment"]["mime_type"], "image/jpeg")
        self.assertEqual(result["_jarvis_image_attachment"]["data"], "ZGVza3RvcC13aW5kb3ctanBlZw==")
        self.assertTrue(image.closed)

    def test_desktop_observation_combines_uia_with_opt_in_screenshot(self) -> None:
        control = SimpleNamespace(element_info=SimpleNamespace(
            name="Save", control_type="Button", automation_id="save-button",
            enabled=True, visible=True,
            rectangle=SimpleNamespace(left=10, top=20, right=90, bottom=50),
        ))
        window = SimpleNamespace(window_text=lambda: "Editor", descendants=lambda: [control])
        registry = ToolRegistry()
        desktop_tools.install_desktop_tools(registry)
        tool = registry.get("desktop.observe_window")
        self.assertIsNotNone(tool)
        self.assertFalse(tool.approval_required)
        private_online = MissionPrivacy("online", prompt_approved_for_cloud=True)
        shared_online = MissionPrivacy("online", prompt_approved_for_cloud=True, desktop_approved_for_cloud=True)
        self.assertNotIn("desktop.observe_window", {row["function"]["name"] for row in registry.schemas(private_online)})
        self.assertIn("desktop.observe_window", {row["function"]["name"] for row in registry.schemas(shared_online)})

        with patch("jarvis.tools.desktop._find_window", return_value=window), patch(
            "jarvis.tools.desktop.capture_window_image",
            return_value={"width": 40, "height": 30, "mime_type": "image/jpeg", "_jarvis_image_attachment": {"data": "aW1hZ2U="}},
        ) as capture:
            result = desktop_tools._observe_window(
                {"title": "Editor", "include_screenshot": True}, None,
            )

        self.assertEqual(result["status"], "complete")
        self.assertEqual(result["layers"]["uia"]["controls"][0]["name"], "Save")
        self.assertEqual(result["layers"]["screenshot"]["status"], "available")
        self.assertTrue(result["captured"])
        self.assertIn("_jarvis_image_attachment", result)
        capture.assert_called_once_with(window)

    def test_desktop_observation_skips_screenshot_by_default_and_keeps_uia_on_capture_error(self) -> None:
        control = SimpleNamespace(element_info=SimpleNamespace(
            name="Open", control_type="Button", automation_id="open-button",
            enabled=True, visible=True,
            rectangle=SimpleNamespace(left=0, top=0, right=40, bottom=20),
        ))
        window = SimpleNamespace(window_text=lambda: "Editor", descendants=lambda: [control])
        with patch("jarvis.tools.desktop._find_window", return_value=window), patch(
            "jarvis.tools.desktop.capture_window_image", side_effect=RuntimeError("private screenshot detail"),
        ) as capture:
            default_result = desktop_tools._observe_window({"title": "Editor"}, None)
            failed_result = desktop_tools._observe_window(
                {"title": "Editor", "include_screenshot": True}, None,
            )

        self.assertEqual(default_result["status"], "complete")
        self.assertEqual(default_result["layers"]["screenshot"]["status"], "not_requested")
        self.assertNotIn("_jarvis_image_attachment", default_result)
        self.assertEqual(failed_result["status"], "partial")
        self.assertEqual(failed_result["layers"]["uia"]["controls"][0]["name"], "Open")
        self.assertEqual(failed_result["layers"]["screenshot"]["error"], "RuntimeError")
        self.assertNotIn("private screenshot detail", str(failed_result))
        capture.assert_called_once()

        broken_uia_window = SimpleNamespace(
            window_text=lambda: "Editor",
            descendants=Mock(side_effect=RuntimeError("private UI Automation detail")),
        )
        with patch("jarvis.tools.desktop._find_window", return_value=broken_uia_window), patch(
            "jarvis.tools.desktop.capture_window_image",
            return_value={"width": 40, "height": 30, "mime_type": "image/jpeg", "_jarvis_image_attachment": {"data": "aW1hZ2U="}},
        ):
            screenshot_only = desktop_tools._observe_window(
                {"title": "Editor", "include_screenshot": True}, None,
            )
        self.assertEqual(screenshot_only["status"], "partial")
        self.assertEqual(screenshot_only["layers"]["uia"]["error"], "RuntimeError")
        self.assertEqual(screenshot_only["layers"]["screenshot"]["status"], "available")
        self.assertIn("_jarvis_image_attachment", screenshot_only)
        self.assertNotIn("private UI Automation detail", str(screenshot_only))

    def test_desktop_wait_for_control_verifies_visible_or_fully_scanned_absence(self) -> None:
        save = SimpleNamespace(element_info=SimpleNamespace(name="Save", visible=True))
        empty = SimpleNamespace(window_text=lambda: "Editor", descendants=lambda: [])
        visible = SimpleNamespace(window_text=lambda: "Editor", descendants=lambda: [save])
        with patch("jarvis.tools.desktop._find_window", side_effect=[empty, visible]), patch(
            "jarvis.tools.desktop.time.sleep", return_value=None,
        ):
            appeared = desktop_tools._wait_for_control({
                "title": "Editor", "control": "Save", "condition": "visible",
                "timeout_seconds": 1, "poll_interval_ms": 100,
            }, None)
        self.assertTrue(appeared["verified"])
        self.assertEqual(appeared["status"], "condition_met")
        self.assertEqual(appeared["match_count"], 1)

        with patch("jarvis.tools.desktop._find_window", return_value=empty):
            absent = desktop_tools._wait_for_control({
                "title": "Editor", "control": "Save", "condition": "absent", "timeout_seconds": 0,
            }, None)
        self.assertTrue(absent["verified"])
        self.assertEqual(absent["status"], "condition_met")

    def test_desktop_wait_for_control_never_claims_absence_after_incomplete_scan(self) -> None:
        class BrokenControl:
            @property
            def element_info(self) -> Any:
                raise RuntimeError("private provider detail")

        window = SimpleNamespace(window_text=lambda: "Editor", descendants=lambda: [BrokenControl()])
        with patch("jarvis.tools.desktop._find_window", return_value=window):
            result = desktop_tools._wait_for_control({
                "title": "Editor", "control": "Save", "condition": "absent", "timeout_seconds": 0,
            }, None)
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "observation_incomplete")
        self.assertNotIn("private provider detail", str(result))

    def test_desktop_wait_for_control_is_bounded_and_cancellable(self) -> None:
        window = SimpleNamespace(window_text=lambda: "Editor", descendants=lambda: [])
        with patch("jarvis.tools.desktop._find_window", return_value=window):
            timed_out = desktop_tools._wait_for_control({
                "title": "Editor", "control": "Save", "condition": "visible", "timeout_seconds": 0,
            }, None)
        self.assertFalse(timed_out["verified"])
        self.assertEqual(timed_out["status"], "condition_not_met")

        cancelled = threading.Event()
        cancelled.set()
        result = desktop_tools._wait_for_control({
            "title": "Editor", "control": "Save", "condition": "visible",
        }, SimpleNamespace(cancellation_event=cancelled))
        self.assertFalse(result["verified"])
        self.assertEqual(result["status"], "cancelled")

        for bad_timeout in (float("nan"), float("inf"), 15.1):
            with self.subTest(timeout=bad_timeout), self.assertRaisesRegex(ValueError, "between 0 and 15"):
                desktop_tools._wait_for_control({
                    "title": "Editor", "control": "Save", "condition": "visible",
                    "timeout_seconds": bad_timeout,
                }, None)


    def test_browser_listing_filters_by_executable_and_caps_results(self) -> None:
        chrome = SimpleNamespace(
            handle=1001,
            element_info=SimpleNamespace(process_id=10),
            window_text=lambda: "Project - Google Chrome",
        )
        discord = SimpleNamespace(
            element_info=SimpleNamespace(process_id=11),
            window_text=lambda: "Discord",
        )
        desktop = SimpleNamespace(windows=lambda visible_only: [chrome, discord])
        with patch("jarvis.tools.desktop._desktop", return_value=desktop), patch(
            "jarvis.tools.browser._process_image_name",
            side_effect=lambda process_id: {10: "chrome.exe", 11: "discord.exe"}[process_id],
        ):
            result = browser_tools._list_windows({}, None)

        self.assertEqual(result["count"], 1)
        self.assertEqual(result["windows"][0]["title"], "Project - Google Chrome")
        self.assertEqual(result["windows"][0]["process"], "chrome.exe")
        self.assertEqual(result["windows"][0]["hwnd"], 1001)

    def test_browser_inspection_redacts_url_secrets_and_bounds_accessible_controls(self) -> None:
        rect = SimpleNamespace(left=0, top=0, right=100, bottom=20)
        address = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Address and search bar", control_type="Edit", automation_id="omnibox",
                enabled=True, visible=True, rectangle=rect,
            ),
            get_value=lambda: "https://user:secret@example.com/private?token=abc#session",
        )
        button = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Reload", control_type="Button", automation_id="reload",
                enabled=True, visible=True, rectangle=rect,
            ),
        )
        window = SimpleNamespace(
            window_text=lambda: "Project - Google Chrome",
            descendants=lambda: [address, button],
        )
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            result = browser_tools._inspect({"title": "Project", "limit": 1}, None)

        self.assertEqual(result["url"], "https://example.com/private?[redacted]")
        self.assertEqual(result["count"], 1)
        self.assertEqual(result["controls"][0]["name"], "Address and search bar")
        serialized = json.dumps(result)
        self.assertNotIn("secret", serialized)
        self.assertNotIn("abc", serialized)
        self.assertNotIn("session", serialized)

    def test_browser_observe_page_text_layer_is_bounded_provenance_tagged_and_excludes_form_values(self) -> None:
        rect = SimpleNamespace(left=0, top=0, right=100, bottom=20)

        def control(control_type: str, name: str, *, automation_id: str = "", visible: bool = True, value: str | None = None) -> Any:
            item = SimpleNamespace(element_info=SimpleNamespace(
                name=name,
                control_type=control_type,
                automation_id=automation_id,
                enabled=True,
                visible=visible,
                rectangle=rect,
            ))
            if value is not None:
                item.get_value = Mock(return_value=value)
            return item

        address = control(
            "Edit", "Address and search bar", automation_id="addressEditBox",
            value="https://example.com/research?token=private#section",
        )
        form_field = control("Edit", "Email", automation_id="email", value="person@example.com")
        heading = control("Heading", "Quarterly report")
        text = control("Text", "Revenue grew 12% year over year")
        link = control("Hyperlink", "View methodology")
        hidden = control("Text", "hidden page content", visible=False)
        window = SimpleNamespace(
            window_text=lambda: "Quarterly report - Chrome",
            descendants=lambda: [address, form_field, heading, text, link, hidden],
        )
        registry = ToolRegistry()
        browser_tools.install_browser_tools(registry)
        tool = registry.get("browser.observe")
        self.assertIsNotNone(tool)
        self.assertFalse(tool.approval_required)
        self.assertIn("include_page_text", tool.parameters["properties"])

        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            result = browser_tools._observe(
                {"title": "Quarterly report", "include_page_text": True}, None,
            )

        expected = "Quarterly report\nRevenue grew 12% year over year\nView methodology"
        snapshot = result["layers"]["page_text"]
        self.assertEqual(snapshot["content"], expected)
        self.assertEqual(snapshot["source_url"], "https://example.com/research?[redacted]")
        self.assertEqual(snapshot["content_sha256"], hashlib.sha256(expected.encode("utf-8")).hexdigest())
        self.assertEqual(snapshot["content_trust"], "untrusted_web_content")
        self.assertEqual(snapshot["status"], "available")
        self.assertNotIn("private", json.dumps(result))
        self.assertNotIn("person@example.com", json.dumps(result))
        form_field.get_value.assert_not_called()

    def test_browser_page_text_enforces_limit_and_rejects_invalid_opt_in(self) -> None:
        control = SimpleNamespace(element_info=SimpleNamespace(
            name="x" * 2_000,
            control_type="Text",
            automation_id="",
            enabled=True,
            visible=True,
            rectangle=SimpleNamespace(left=0, top=0, right=100, bottom=20),
        ))
        window = SimpleNamespace(window_text=lambda: "Long page - Edge", descendants=lambda: [control])
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "msedge.exe")) as find_window:
            with self.assertRaises(ValueError):
                browser_tools._observe(
                    {"title": "Long page", "include_page_text": "true"}, None,
                )
            find_window.assert_not_called()
            result = browser_tools._browser_page_text(window, 512)

        self.assertEqual(result["characters"], 512)
        self.assertTrue(result["truncated"])

    def test_browser_link_click_requires_one_exact_visible_enabled_match(self) -> None:
        def link(name: str, *, enabled: bool = True, visible: bool = True) -> Any:
            return SimpleNamespace(
                element_info=SimpleNamespace(
                    name=name, control_type="Hyperlink", enabled=enabled, visible=visible,
                ),
                click_input=Mock(),
            )

        unique = link("Project documentation")
        disabled_duplicate = link("Project documentation", enabled=False)
        window = SimpleNamespace(descendants=lambda: [disabled_duplicate, unique], window_text=lambda: "Docs - Google Chrome")
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            result = browser_tools._click_link({"title": "Docs", "link": "project documentation"}, None)
            self.assertEqual(result["clicked_link"], "project documentation")
            unique.click_input.assert_called_once_with()

            ambiguous = link("Project documentation")
            window.descendants = lambda: [unique, ambiguous]
            with self.assertRaisesRegex(LookupError, "found 2"):
                browser_tools._click_link({"title": "Docs", "link": "Project documentation"}, None)
            ambiguous.click_input.assert_not_called()

    def test_browser_fill_sets_one_exact_field_and_verifies_without_submitting_or_echoing_value(self) -> None:
        value = "a private search phrase"

        def edit(name: str, automation_id: str, *, enabled: bool = True, visible: bool = True) -> Any:
            state = SimpleNamespace(value="previous")
            info = SimpleNamespace(
                name=name,
                automation_id=automation_id,
                control_type="Edit",
                enabled=enabled,
                visible=visible,
                element=SimpleNamespace(CurrentIsPassword=False),
            )
            control = SimpleNamespace(
                element_info=info,
                is_editable=Mock(return_value=True),
                get_value=lambda: state.value,
                set_edit_text=Mock(side_effect=lambda new_value: setattr(state, "value", new_value)),
            )
            return control, state

        disabled, _ = edit("Search", "search-disabled", enabled=False)
        hidden, _ = edit("Search", "search-hidden", visible=False)
        target, state = edit("Search", "search-box")
        window = SimpleNamespace(descendants=lambda: [disabled, hidden, target], window_text=lambda: "News - Chrome")
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            result = browser_tools._fill_field({"title": "News", "field": "search-box", "value": value}, None)

        self.assertEqual(state.value, value)
        target.set_edit_text.assert_called_once_with(value)
        self.assertTrue(result["verified"])
        self.assertFalse(result["submitted"])
        self.assertNotIn(value, json.dumps(result))

    def test_browser_fill_rejects_password_ambiguous_unclassified_and_read_only_fields(self) -> None:
        def edit(name: str, *, password: bool = False, editable: bool = True) -> Any:
            state = SimpleNamespace(value="unchanged")
            control = SimpleNamespace(
                element_info=SimpleNamespace(
                    name=name,
                    automation_id=name.casefold().replace(" ", "-"),
                    control_type="Edit",
                    enabled=True,
                    visible=True,
                    element=SimpleNamespace(CurrentIsPassword=password),
                ),
                is_editable=Mock(return_value=editable),
                get_value=lambda: state.value,
                set_edit_text=Mock(side_effect=lambda new_value: setattr(state, "value", new_value)),
            )
            return control, state

        password_field, password_state = edit("Password", password=True)
        window = SimpleNamespace(descendants=lambda: [password_field], window_text=lambda: "Sign in - Chrome")
        arguments = {"title": "Sign in", "field": "Password", "value": "secret"}
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            with self.assertRaisesRegex(PermissionError, "Password fields"):
                browser_tools._fill_field(arguments, None)
        password_field.set_edit_text.assert_not_called()
        self.assertEqual(password_state.value, "unchanged")

        first, _ = edit("Email")
        second, _ = edit("Email")
        window.descendants = lambda: [first, second]
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            with self.assertRaisesRegex(LookupError, "found 2"):
                browser_tools._fill_field({"title": "Sign in", "field": "Email", "value": "a@example.com"}, None)
        first.set_edit_text.assert_not_called()
        second.set_edit_text.assert_not_called()

        read_only, state = edit("Read only", editable=False)
        window.descendants = lambda: [read_only]
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            with self.assertRaisesRegex(PermissionError, "read-only"):
                browser_tools._fill_field({"title": "Sign in", "field": "Read only", "value": "ignored"}, None)
        read_only.set_edit_text.assert_not_called()
        self.assertEqual(state.value, "unchanged")

        unclassified = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Unknown field", automation_id="unknown-field", control_type="Edit", enabled=True, visible=True,
                element=SimpleNamespace(),
            ),
            is_editable=Mock(return_value=True),
            get_value=Mock(return_value="unchanged"),
            set_edit_text=Mock(),
        )
        window.descendants = lambda: [unclassified]
        with patch("jarvis.tools.browser._find_browser_window", return_value=(window, "chrome.exe")):
            with self.assertRaisesRegex(RuntimeError, "could not determine"):
                browser_tools._fill_field({"title": "Sign in", "field": "Unknown field", "value": "ignored"}, None)
        unclassified.set_edit_text.assert_not_called()

    def test_desktop_field_entry_targets_exact_ui_and_waits_for_approval(self) -> None:
        state = SimpleNamespace(value="old display name")
        control = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Device name",
                automation_id="device-name-input",
                control_type="Edit",
                enabled=True,
                visible=True,
                element=SimpleNamespace(CurrentIsPassword=False),
            ),
            is_editable=Mock(return_value=True),
            get_value=lambda: state.value,
            set_edit_text=Mock(side_effect=lambda value: setattr(state, "value", value)),
        )
        window = SimpleNamespace(descendants=lambda: [control], window_text=lambda: "System settings")
        registry = ToolRegistry()
        desktop_tools.install_desktop_tools(registry)

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", ())
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Update device label", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                arguments = {"title": "System settings", "field": "device-name-input", "value": "Jarvis workstation"}
                with patch("jarvis.tools.desktop._find_window", return_value=window):
                    denied = registry.execute("desktop.set_text_field", arguments, context, lambda _tool, _args: False)
                    self.assertEqual(denied["status"], "denied")
                    self.assertEqual(state.value, "old display name")
                    control.set_edit_text.assert_not_called()

                    result = registry.execute("desktop.set_text_field", arguments, context, lambda _tool, _args: True)

        self.assertEqual(state.value, "Jarvis workstation")
        control.set_edit_text.assert_called_once_with("Jarvis workstation")
        self.assertTrue(result["verified"])
        self.assertNotIn("Jarvis workstation", json.dumps(result))

    def test_desktop_form_control_sets_checkbox_and_exact_dropdown_option_with_approval(self) -> None:
        checkbox_state = SimpleNamespace(value=0)
        checkbox = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Enable notifications", automation_id="notifications", control_type="CheckBox",
                enabled=True, visible=True,
            ),
            get_toggle_state=lambda: checkbox_state.value,
            toggle=Mock(side_effect=lambda: setattr(checkbox_state, "value", 1 - checkbox_state.value)),
        )
        dropdown_state = SimpleNamespace(value="Standard")
        dropdown = SimpleNamespace(
            element_info=SimpleNamespace(
                name="Privacy level", automation_id="privacy-level", control_type="ComboBox",
                enabled=True, visible=True,
            ),
            texts=Mock(return_value=["Standard", "Private"]),
            selected_text=lambda: dropdown_state.value,
            select=Mock(side_effect=lambda value: setattr(dropdown_state, "value", value)),
        )
        window = SimpleNamespace(descendants=lambda: [checkbox, dropdown], window_text=lambda: "Application settings")
        registry = ToolRegistry()
        desktop_tools.install_desktop_tools(registry)

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", ())
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Set application preferences", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                checkbox_args = {
                    "title": "Application settings", "field": "notifications",
                    "control_type": "checkbox", "value": "checked",
                }
                with patch("jarvis.tools.desktop._find_window", return_value=window):
                    denied = registry.execute("desktop.set_form_control", checkbox_args, context, lambda _tool, _args: False)
                    self.assertEqual(denied["status"], "denied")
                    self.assertEqual(checkbox_state.value, 0)
                    checkbox.toggle.assert_not_called()

                    result = registry.execute("desktop.set_form_control", checkbox_args, context, lambda _tool, _args: True)
                    combo_result = registry.execute(
                        "desktop.set_form_control",
                        {"title": "Application settings", "field": "privacy-level", "control_type": "dropdown", "value": "Private"},
                        context,
                        lambda _tool, _args: True,
                    )
                    unchanged = registry.execute(
                        "desktop.set_form_control", checkbox_args, context, lambda _tool, _args: True,
                    )

        self.assertEqual(checkbox_state.value, 1)
        self.assertEqual(checkbox.toggle.call_count, 1)
        self.assertTrue(result["verified"])
        self.assertTrue(combo_result["verified"])
        self.assertTrue(combo_result["changed"])
        self.assertEqual(dropdown_state.value, "Private")
        self.assertFalse(unchanged["changed"])
        self.assertNotIn("Private", json.dumps(combo_result))

        dropdown_state.value = "Standard"
        with patch("jarvis.tools.desktop._find_window", return_value=window):
            with self.assertRaisesRegex(LookupError, "found 0"):
                desktop_tools._set_form_control(
                    {"title": "Application settings", "field": "privacy-level", "control_type": "dropdown", "value": "Priv"},
                    None,
                )
        dropdown.select.assert_called_once_with("Private")
        self.assertEqual(dropdown_state.value, "Standard")

    def test_declined_approval_never_executes_tool(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            calls: list[dict[str, Any]] = []
            registry = ToolRegistry()
            registry.add(Tool(
                name="test.change",
                description="Test guarded action",
                parameters={"type": "object", "properties": {"value": {"type": "string"}}, "required": ["value"], "additionalProperties": False},
                sensitivity="local_execution",
                execute=lambda args, _context: calls.append(args),
                approval_required=True,
            ))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("test", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                result = registry.execute("test.change", {"value": "x"}, context, lambda _tool, _args: False)
                self.assertEqual(result["status"], "denied")
                self.assertEqual(calls, [])

    def test_online_mission_without_prompt_approval_stops_before_provider_or_storage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider = QueueProvider(ModelResponse(text="should not run"))
            online = ProviderSettings("fake", "online", "https://model.example", "model", "", 5)
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "online", online, lambda _tool, _args: False, ToolRegistry(), provider)
                with self.assertRaises(PrivacyError):
                    runner.start("private request")
                self.assertEqual(provider.requests, [])
                self.assertEqual(store.list_missions(), [])

    def test_doctor_reports_configuration_without_claiming_connectivity(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "doctor"])
            self.assertEqual(status, 0)
            self.assertIn("opencode: configured; online;", output.getvalue())
            self.assertIn("connectivity: not probed by doctor", output.getvalue())
            self.assertNotIn("opencode: ready", output.getvalue())


class AgentSwarmTests(unittest.TestCase):
    def test_workers_can_select_configured_local_provider_profiles(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", ())
            lead = ProviderSettings("fake", "local", "http://127.0.0.1:8000/v1", "lead-model", "", context_window_tokens=8192)
            fast = ProviderSettings("fake", "local", "http://127.0.0.1:8000/v1", "fast-model", "", context_window_tokens=8192)
            deep = ProviderSettings("fake", "local", "http://127.0.0.1:8000/v1", "deep-model", "", context_window_tokens=8192)
            profiles = {"lead": lead, "fast": fast, "deep": deep}
            registry = ToolRegistry()
            agent_tools.install_agent_tools(registry, lead, profiles, "lead")
            schema = registry.get("agents.parallel").provider_schema()["function"]["parameters"]
            self.assertEqual(schema["properties"]["tasks"]["items"]["properties"]["provider"]["enum"], ["deep", "fast", "lead"])
            tasks = [
                {"name": "quick", "task": "Summarize the request briefly", "provider": "fast"},
                {"name": "review", "task": "Check the request carefully", "provider": "deep"},
            ]
            used_models: list[str] = []

            def provider_factory(provider_settings: ProviderSettings) -> QueueProvider:
                used_models.append(provider_settings.model)
                return QueueProvider(ModelResponse(text=f"completed by {provider_settings.model}"))

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("route independent workers", "lead", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with patch("jarvis.tools.agents.create_provider", side_effect=provider_factory):
                    result = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)
                budget = store.get_mission_model_budget(
                    mission_id,
                    settings.max_mission_model_tokens,
                    settings.max_mission_model_requests,
                )

            self.assertEqual(result["completed"], 2)
            self.assertCountEqual(used_models, ["fast-model", "deep-model"])
            self.assertEqual({worker["provider"] for worker in result["workers"]}, {"fast", "deep"})
            self.assertEqual(budget["requests"], 2)

    def test_worker_checkpoints_resume_pending_reads_after_reopen_and_reuse_completed_worker(self) -> None:
        class ScriptedWorkerProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                user_message = next(message["content"] for message in request.messages if message["role"] == "user")
                worker_name = user_message.split("YOUR INDEPENDENT TASK (", 1)[1].split("):", 1)[0]
                if worker_name == "reader" and not any(message["role"] == "tool" for message in request.messages):
                    return ModelResponse(
                        tool_calls=[
                            ToolCall("read-a", "files.read", {"path": str(first_file)}),
                            ToolCall("read-b", "files.read", {"path": str(second_file)}),
                        ]
                    )
                return ModelResponse(text=f"{worker_name} finished after recovery")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            first_file = root / "first.txt"
            second_file = root / "second.txt"
            first_file.write_text("first evidence", encoding="utf-8")
            second_file.write_text("second evidence", encoding="utf-8")
            settings = make_settings(base / "data", (root,))
            provider_settings = ProviderSettings("fake", "local", "http://local.test", "test", "", context_window_tokens=8192)
            tasks = [
                {"name": "reader", "task": "Read both assigned files", "tools": ["files.read"], "roots": [str(root)]},
                {"name": "reviewer", "task": "Review the assigned question independently"},
            ]
            read_paths: list[str] = []
            provider_instances: list[ScriptedWorkerProvider] = []

            def provider_factory(_settings: ProviderSettings) -> ScriptedWorkerProvider:
                provider = ScriptedWorkerProvider()
                provider_instances.append(provider)
                return provider

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Inspect evidence", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_file_tools(registry)
                agent_tools.install_agent_tools(registry, provider_settings)
                original_execute = ToolRegistry.execute

                def read_tool(
                    tool_registry: ToolRegistry,
                    name: str,
                    arguments: dict[str, Any],
                    tool_context: ToolContext,
                    approve: Any,
                ) -> Any:
                    if name == "files.read":
                        path = str(Path(arguments["path"]).resolve())
                        read_paths.append(path)
                        content = Path(path).read_bytes()
                        return {
                            "path": path,
                            "sha256": hashlib.sha256(content).hexdigest(),
                            "size_bytes": len(content),
                            "content": content.decode("utf-8"),
                        }
                    return original_execute(tool_registry, name, arguments, tool_context, approve)

                original_save = store.save_agent_worker_checkpoint

                def interrupt_after_first_read(
                    saved_mission_id: str,
                    worker_key: str,
                    status: str,
                    checkpoint: dict[str, Any],
                ) -> None:
                    original_save(saved_mission_id, worker_key, status, checkpoint)
                    pending_index = checkpoint.get("pending_tool_index")
                    if (
                        status == "running"
                        and pending_index == 1
                        and "YOUR INDEPENDENT TASK (reader):" in checkpoint["messages"][1]["content"]
                    ):
                        raise RuntimeError("simulated interruption after first saved read")

                with patch("jarvis.tools.agents.create_provider", side_effect=provider_factory):
                    with patch.object(store, "save_agent_worker_checkpoint", side_effect=interrupt_after_first_read):
                        with patch.object(ToolRegistry, "execute", new=read_tool):
                            first_result = registry.execute(
                                "agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False
                            )

            self.assertEqual(first_result["completed"], 1)
            self.assertEqual(read_paths, [str(first_file.resolve())])

            with StateStore(settings.database_path) as reopened:
                context = ToolContext(settings, reopened, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_file_tools(registry)
                agent_tools.install_agent_tools(registry, provider_settings)
                original_execute = ToolRegistry.execute

                def read_tool_after_restart(
                    tool_registry: ToolRegistry,
                    name: str,
                    arguments: dict[str, Any],
                    tool_context: ToolContext,
                    approve: Any,
                ) -> Any:
                    if name == "files.read":
                        path = str(Path(arguments["path"]).resolve())
                        read_paths.append(path)
                        content = Path(path).read_bytes()
                        return {
                            "path": path,
                            "sha256": hashlib.sha256(content).hexdigest(),
                            "size_bytes": len(content),
                            "content": content.decode("utf-8"),
                        }
                    return original_execute(tool_registry, name, arguments, tool_context, approve)

                with patch("jarvis.tools.agents.create_provider", side_effect=provider_factory):
                    with patch.object(ToolRegistry, "execute", new=read_tool_after_restart):
                        resumed = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)
                second_file.write_text("changed second evidence", encoding="utf-8")
                with patch("jarvis.tools.agents.create_provider", side_effect=provider_factory):
                    with patch.object(ToolRegistry, "execute", new=read_tool_after_restart):
                        refreshed = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)
                budget = reopened.get_mission_model_budget(
                    mission_id,
                    settings.max_mission_model_tokens,
                    settings.max_mission_model_requests,
                )
                events = reopened.list_mission_events(mission_id, 500)

            self.assertEqual(resumed["completed"], 2)
            self.assertEqual(refreshed["completed"], 2)
            self.assertEqual(
                read_paths,
                [str(first_file.resolve()), str(second_file.resolve()), str(first_file.resolve()), str(second_file.resolve())],
            )
            self.assertEqual(len(provider_instances), 4)
            self.assertEqual(sum(len(provider.requests) for provider in provider_instances), 5)
            self.assertEqual(budget["requests"], 5)
            self.assertTrue(any(event["kind"] == "agent_worker_reused" and event["details"].get("name") == "reviewer" for event in events))
            self.assertTrue(any(event["kind"] == "agent_worker_checkpoint_invalidated" for event in events))

    def test_workers_create_isolated_artifacts_and_export_requires_approval(self) -> None:
        class WorkspaceProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                user_message = next(message["content"] for message in request.messages if message["role"] == "user")
                worker_name = user_message.split("YOUR INDEPENDENT TASK (", 1)[1].split("):", 1)[0]
                if not any(message["role"] == "tool" for message in request.messages):
                    available = {schema["function"]["name"] for schema in request.tools}
                    self_tool = "workspace.write_text"
                    if self_tool not in available:
                        raise AssertionError("Workspace-enabled worker did not receive workspace tools")
                    return ModelResponse(
                        tool_calls=[
                            ToolCall(
                                f"write-{worker_name}",
                                self_tool,
                                {"name": "summary.md", "content": f"Artifact drafted by {worker_name}."},
                            )
                        ]
                    )
                return ModelResponse(text=f"{worker_name} finished its artifact")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            settings = make_settings(base / "data", (root,))
            provider_settings = ProviderSettings("fake", "local", "http://local.test", "test", "", context_window_tokens=8192)
            tasks = [
                {"name": "draft-a", "task": "Create a concise draft", "workspace": True},
                {"name": "draft-b", "task": "Create an independent draft", "workspace": True},
            ]
            providers: list[WorkspaceProvider] = []

            def provider_factory(_settings: ProviderSettings) -> WorkspaceProvider:
                provider = WorkspaceProvider()
                providers.append(provider)
                return provider

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Draft two independent reports", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_file_tools(registry)
                agent_tools.install_agent_tools(registry, provider_settings)
                with patch("jarvis.tools.agents.create_provider", side_effect=provider_factory):
                    result = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)

                self.assertEqual(result["completed"], 2)
                self.assertEqual(len(providers), 2)
                self.assertNotEqual(result["workers"][0]["worker_id"], result["workers"][1]["worker_id"])
                self.assertEqual([worker["artifacts"][0]["name"] for worker in result["workers"]], ["summary.md", "summary.md"])
                worker_id = result["workers"][0]["worker_id"]

            with StateStore(settings.database_path) as reopened:
                context = ToolContext(settings, reopened, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_file_tools(registry)
                agent_tools.install_agent_tools(registry, provider_settings)
                read = registry.execute(
                    "agents.read_artifact",
                    {"worker_id": worker_id, "name": "summary.md", "offset": 0},
                    context,
                    lambda _tool, _args: False,
                )
                self.assertIn("Artifact drafted by draft-a.", read["content"])
                self.assertEqual(read["next_offset"], None)
                second_read = registry.execute(
                    "agents.read_artifact",
                    {"worker_id": result["workers"][1]["worker_id"], "name": "summary.md", "offset": 0},
                    context,
                    lambda _tool, _args: False,
                )
                self.assertIn("Artifact drafted by draft-b.", second_read["content"])
                self.assertNotIn("draft-a", second_read["content"])

                destination = root / "approved-report.md"
                artifact_text = reopened.load_agent_worker_checkpoint(mission_id, worker_id)["checkpoint"]["workspace_files"]["summary.md"]
                export_args = {"path": str(destination), "content": artifact_text}
                denied = registry.execute("files.create_text", export_args, context, lambda _tool, _args: False)
                self.assertEqual(denied["status"], "denied")
                self.assertFalse(destination.exists())
                exported = registry.execute("files.create_text", export_args, context, lambda _tool, _args: True)
                self.assertEqual(destination.read_text(encoding="utf-8"), "Artifact drafted by draft-a.")
                self.assertEqual(exported["created"], str(destination.resolve()))

                unsafe_context = ToolContext(
                    settings,
                    reopened,
                    MissionPrivacy("local"),
                    mission_id,
                    workspace_files={"large.md": "A" * 9_000},
                )
                unsafe_registry = ToolRegistry()
                workspace_tools.install_worker_workspace_tools(unsafe_registry)
                remainder = unsafe_registry.execute(
                    "workspace.read_text",
                    {"name": "large.md", "offset": 8_000},
                    unsafe_context,
                    lambda _tool, _args: False,
                )
                self.assertEqual(remainder["total_chars"], 9_000)
                self.assertEqual(remainder["next_offset"], None)
                with self.assertRaisesRegex(ValueError, "plain filename"):
                    unsafe_registry.execute(
                        "workspace.write_text",
                        {"name": "../escape.md", "content": "not outside"},
                        unsafe_context,
                        lambda _tool, _args: False,
                    )
                self.assertEqual(set(unsafe_context.workspace_files), {"large.md"})

    def test_interrupting_parallel_workers_preserves_pending_tool_calls_for_resume(self) -> None:
        reader_started = threading.Event()
        read_calls: list[str] = []

        class InterruptibleProvider:
            def complete(self, request: ModelRequest) -> ModelResponse:
                user_message = next(message["content"] for message in request.messages if message["role"] == "user")
                worker_name = user_message.split("YOUR INDEPENDENT TASK (", 1)[1].split("):", 1)[0]
                if worker_name == "reader":
                    reader_started.set()
                    return ModelResponse(
                        tool_calls=[ToolCall("deferred-read", "files.read", {"path": str(note_path)})]
                    )
                return ModelResponse(text="reviewer finished")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            note_path = root / "note.txt"
            note_path.write_text("resume this read", encoding="utf-8")
            settings = make_settings(base / "data", (root,))
            provider_settings = ProviderSettings("fake", "local", "http://local.test", "test", "", context_window_tokens=8192)
            tasks = [
                {"name": "reader", "task": "Read the note", "tools": ["files.read"], "roots": [str(root)]},
                {"name": "reviewer", "task": "Review independently"},
            ]

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Read and review", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_file_tools(registry)
                agent_tools.install_agent_tools(registry, provider_settings)
                original_execute = ToolRegistry.execute

                def track_reads(
                    tool_registry: ToolRegistry,
                    name: str,
                    arguments: dict[str, Any],
                    tool_context: ToolContext,
                    approve: Any,
                ) -> Any:
                    if name == "files.read":
                        read_calls.append(arguments["path"])
                    return original_execute(tool_registry, name, arguments, tool_context, approve)

                def interrupt_when_reader_starts(_futures: Any) -> Any:
                    if not reader_started.wait(timeout=2):
                        raise AssertionError("Reader provider did not start")
                    raise KeyboardInterrupt()

                with patch("jarvis.tools.agents.create_provider", side_effect=lambda _settings: InterruptibleProvider()):
                    with patch("jarvis.tools.agents.as_completed", side_effect=interrupt_when_reader_starts):
                        with patch.object(ToolRegistry, "execute", new=track_reads):
                            with self.assertRaises(KeyboardInterrupt):
                                registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)

                rows = store._db.execute(
                    "SELECT worker_key, status FROM agent_worker_checkpoints WHERE mission_id=?",
                    (mission_id,),
                ).fetchall()
                reader_checkpoint = next(
                    checkpoint
                    for row in rows
                    if row["status"] == "running"
                    for checkpoint in [store.load_agent_worker_checkpoint(mission_id, row["worker_key"])]
                    if checkpoint and checkpoint["checkpoint"]["pending_tool_calls"]
                )
                events = store.list_mission_events(mission_id, 500)

            self.assertEqual(read_calls, [])
            self.assertEqual(len(reader_checkpoint["checkpoint"]["pending_tool_calls"]), 1)
            self.assertTrue(any(event["kind"] == "agent_workers_paused" for event in events))

            with StateStore(settings.database_path) as reopened:
                context = ToolContext(settings, reopened, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_file_tools(registry)
                agent_tools.install_agent_tools(registry, provider_settings)

                def resume_provider_factory(_settings: ProviderSettings) -> QueueProvider:
                    return QueueProvider(ModelResponse(text="reader resumed safely"))

                with patch("jarvis.tools.agents.create_provider", side_effect=resume_provider_factory):
                    with patch.object(ToolRegistry, "execute", new=track_reads):
                        resumed = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)
                budget = reopened.get_mission_model_budget(
                    mission_id,
                    settings.max_mission_model_tokens,
                    settings.max_mission_model_requests,
                )
                call_actors = [row["actor"] for row in reopened._db.execute(
                    "SELECT actor FROM mission_model_calls WHERE mission_id=? ORDER BY created_at, rowid",
                    (mission_id,),
                ).fetchall()]

            self.assertEqual(resumed["completed"], 2)
            self.assertEqual(read_calls, [str(note_path)])
            self.assertEqual(call_actors.count("agent:reader"), 2, call_actors)
            self.assertIn(call_actors.count("agent:reviewer"), {1, 2}, call_actors)
            self.assertEqual(budget["requests"], len(call_actors))

    def test_worker_provider_routes_cannot_expand_mission_cloud_approval(self) -> None:
        local = ProviderSettings("fake", "local", "http://127.0.0.1:8000/v1", "local-model", "", context_window_tokens=8192)
        online = ProviderSettings("fake", "online", "https://api.example/v1", "online-model", "", context_window_tokens=8192)
        online_alias = ProviderSettings("fake", "online", "https://api.example/v1", "online-fast-model", "", context_window_tokens=8192)
        foreign_online = ProviderSettings("fake", "online", "https://other.example/v1", "foreign-model", "", context_window_tokens=8192)

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", ())
            registry = ToolRegistry()
            agent_tools.install_agent_tools(registry, local, {"local": local, "cloud": online}, "local")
            tasks = [
                {"name": "cloud-a", "task": "Analyze part one", "provider": "cloud"},
                {"name": "cloud-b", "task": "Analyze part two", "provider": "cloud"},
            ]
            with StateStore(settings.database_path) as store:
                local_mission = store.create_mission("stay local", "local", {"locality": "local"}, [])
                local_context = ToolContext(settings, store, MissionPrivacy("local"), local_mission)
                with patch("jarvis.tools.agents.create_provider") as provider_factory:
                    local_result = registry.execute("agents.parallel", {"tasks": tasks}, local_context, lambda _tool, _args: False)

                approved_online_registry = ToolRegistry()
                agent_tools.install_agent_tools(
                    approved_online_registry,
                    online,
                    {"lead": online, "fast": online_alias, "foreign": foreign_online},
                    "lead",
                )
                online_mission = store.create_mission("stay on approved endpoint", "online", {"locality": "online"}, [])
                online_context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("online", prompt_approved_for_cloud=True),
                    online_mission,
                )
                foreign_tasks = [
                    {"name": "foreign-a", "task": "Analyze part one", "provider": "foreign"},
                    {"name": "foreign-b", "task": "Analyze part two", "provider": "foreign"},
                ]
                with patch("jarvis.tools.agents.create_provider") as provider_factory_online:
                    online_result = approved_online_registry.execute(
                        "agents.parallel", {"tasks": foreign_tasks}, online_context, lambda _tool, _args: False,
                    )
                routed_models: list[str] = []

                def approved_provider_factory(provider_settings: ProviderSettings) -> QueueProvider:
                    routed_models.append(provider_settings.model)
                    return QueueProvider(ModelResponse(text="completed on approved endpoint"))

                same_endpoint_tasks = [
                    {"name": "fast-a", "task": "Summarize quickly", "provider": "fast"},
                    {"name": "fast-b", "task": "Check the summary", "provider": "fast"},
                ]
                with patch("jarvis.tools.agents.create_provider", side_effect=approved_provider_factory):
                    same_endpoint_result = approved_online_registry.execute(
                        "agents.parallel", {"tasks": same_endpoint_tasks}, online_context, lambda _tool, _args: False,
                    )

            provider_factory.assert_not_called()
            provider_factory_online.assert_not_called()
            self.assertEqual(local_result["completed"], 0)
            self.assertTrue(all("online mission with cloud approval" in worker["error"] for worker in local_result["workers"]))
            self.assertEqual(online_result["completed"], 0)
            self.assertTrue(all("same endpoint approved" in worker["error"] for worker in online_result["workers"]))
            self.assertEqual(same_endpoint_result["completed"], 2)
            self.assertEqual(routed_models, ["online-fast-model", "online-fast-model"])

    def test_workers_can_read_only_inside_explicit_subroots_and_cannot_escalate_tools(self) -> None:
        class ScriptedWorkerProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []
                self.worker_name = ""

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                user_content = next(message["content"] for message in request.messages if message["role"] == "user")
                worker_name = user_content.split("YOUR INDEPENDENT TASK (", 1)[1].split("):", 1)[0]
                self.worker_name = worker_name
                if not any(message.get("role") == "tool" for message in request.messages):
                    if worker_name == "reasoner":
                        return ModelResponse(text="Reasoned from the assigned context")
                    if worker_name == "reader":
                        call = ToolCall("reader-call", "files.read", {"path": str(allowed_file)})
                    elif worker_name == "escape":
                        call = ToolCall("escape-call", "files.read", {"path": str(outside_scope_file)})
                    else:
                        call = ToolCall(
                            "write-call",
                            "files.create_text",
                            {"path": str(write_target), "content": "must not be created"},
                        )
                    return ModelResponse(tool_calls=[call])
                return ModelResponse(text=f"{worker_name} finished its assigned task")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            granted_root = base / "granted"
            scoped_root = granted_root / "project"
            scoped_root.mkdir(parents=True)
            allowed_file = scoped_root / "notes.docx"
            with zipfile.ZipFile(allowed_file, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("word/document.xml", "<document><p>allowed-only evidence</p></document>")
            outside_scope_file = granted_root / "private.txt"
            outside_scope_file.write_text("outside worker scope", encoding="utf-8")
            write_target = scoped_root / "worker-write.txt"
            settings = make_settings(base / "data", (granted_root,))
            provider_settings = ProviderSettings("fake", "local", "http://local.test", "test", "", context_window_tokens=8192)
            providers: list[ScriptedWorkerProvider] = []

            def provider_factory(_settings: ProviderSettings) -> ScriptedWorkerProvider:
                provider = ScriptedWorkerProvider()
                providers.append(provider)
                return provider

            registry = ToolRegistry()
            install_file_tools(registry)
            agent_tools.install_agent_tools(registry, provider_settings)
            task_scope = {"tools": ["files.read"], "roots": [str(scoped_root)]}
            tasks = [
                {"name": "reader", "task": "Read the assigned note", **task_scope},
                {"name": "escape", "task": "Try to read a sibling folder", **task_scope},
                {"name": "writer", "task": "Try to write a file", **task_scope},
                {"name": "reasoner", "task": "Analyze the assigned question without tools"},
            ]

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Inspect project notes", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with patch("jarvis.tools.agents.create_provider", side_effect=provider_factory):
                    result = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)

                events = store.list_mission_events(mission_id, 500)
                model_budget = store.get_mission_model_budget(
                    mission_id,
                    settings.max_mission_model_tokens,
                    settings.max_mission_model_requests,
                )

            self.assertEqual(result["completed"], 4)
            self.assertEqual(model_budget["requests"], 7)
            self.assertGreater(model_budget["accounted_tokens"], 0)
            self.assertEqual(model_budget["reserved_tokens"], 0)
            self.assertEqual([worker["name"] for worker in result["workers"]], ["reader", "escape", "writer", "reasoner"])
            self.assertFalse(write_target.exists())
            self.assertEqual(len(providers), 4)
            reader_sources = next(worker["sources"] for worker in result["workers"] if worker["name"] == "reader")
            self.assertEqual(len(reader_sources), 1)
            self.assertEqual(reader_sources[0]["path"], str(allowed_file.resolve()))
            self.assertEqual(reader_sources[0]["sha256"], hashlib.sha256(allowed_file.read_bytes()).hexdigest())
            reader_completion = next(
                event for event in events
                if event["kind"] == "agent_worker_completed" and event["details"].get("name") == "reader"
            )
            self.assertEqual(reader_completion["details"]["sources"], reader_sources)
            providers_by_name = {provider.worker_name: provider for provider in providers}
            for worker_name in ("reader", "escape", "writer"):
                provider = providers_by_name[worker_name]
                offered = {schema["function"]["name"] for schema in provider.requests[0].tools}
                self.assertEqual(offered, {"files.read"})
            self.assertEqual(providers_by_name["reasoner"].requests[0].tools, [])
            reader_result = next(
                message["content"]
                for message in providers_by_name["reader"].requests[1].messages
                if message["role"] == "tool"
            )
            self.assertIn("allowed-only evidence", reader_result)
            self.assertNotIn("outside worker scope", reader_result)
            escape_result = next(
                message["content"]
                for message in providers_by_name["escape"].requests[1].messages
                if message["role"] == "tool"
            )
            self.assertIn("Path is outside all granted roots", escape_result)
            writer_result = next(
                message["content"]
                for message in providers_by_name["writer"].requests[1].messages
                if message["role"] == "tool"
            )
            self.assertIn("not available to this worker", writer_result)
            logged = [(event["kind"], event["details"]) for event in events]
            self.assertTrue(any(kind == "tool_completed" and details.get("actor") == "agent:reader" for kind, details in logged))
            self.assertTrue(any(kind == "tool_error" and details.get("actor") == "agent:escape" for kind, details in logged))
            self.assertTrue(any(kind == "agent_tool_rejected" and details.get("actor") == "agent:writer" for kind, details in logged))

    def test_mission_runner_reconciles_parallel_worker_findings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", ())
            # The complete built-in tool catalog plus the worker summaries must
            # fit; 8K correctly pauses before the first model call.
            provider_settings = ProviderSettings("fake", "local", "http://local.test", "test", "", context_window_tokens=24_576)
            parent = QueueProvider(
                ModelResponse(
                    tool_calls=[
                        ToolCall(
                            "parallel-call",
                            "agents.parallel",
                            {
                                "tasks": [
                                    {"name": "research", "task": "Find evidence"},
                                    {"name": "review", "task": "Look for counterexamples"},
                                ]
                            },
                        )
                    ]
                ),
                ModelResponse(text="I reconciled both worker reports."),
            )
            workers: list[QueueProvider] = []

            def worker_factory(_settings: ProviderSettings) -> QueueProvider:
                worker = QueueProvider(ModelResponse(text="Independent evidence from this worker."))
                workers.append(worker)
                return worker

            with StateStore(settings.database_path) as store:
                runner = MissionRunner(
                    settings,
                    store,
                    "local",
                    provider_settings,
                    lambda _tool, _args: False,
                    provider=parent,
                )
                with patch("jarvis.tools.agents.create_provider", side_effect=worker_factory):
                    result = runner.start("Compare both independent findings")
                mission = store.load_mission(result.mission_id)
                events = store.list_mission_events(result.mission_id, 500)

            self.assertEqual(result.status, "completed", result.text)
            self.assertEqual(result.text, "I reconciled both worker reports.")
            self.assertEqual(len(workers), 2)
            self.assertEqual(len(parent.requests), 2)
            second_request = parent.requests[1]
            parallel_result = next(message["content"] for message in second_request.messages if message["role"] == "tool")
            self.assertEqual(parallel_result.count("Independent evidence from this worker."), 2, f"len={len(parallel_result)} {parallel_result}")
            self.assertEqual(mission["status"], "completed")
            self.assertEqual(sum(event["kind"] == "agent_worker_completed" for event in events), 2)

    def test_online_file_workers_require_the_mission_file_sharing_grant(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            settings = make_settings(base / "data", (root,))
            provider_settings = ProviderSettings("fake", "online", "https://model.example", "test", "", context_window_tokens=8192)
            registry = ToolRegistry()
            install_file_tools(registry)
            agent_tools.install_agent_tools(registry, provider_settings)
            tasks = [
                {"name": "reader-a", "task": "Inspect one file", "tools": ["files.read"], "roots": [str(root)]},
                {"name": "reader-b", "task": "Inspect another file", "tools": ["files.read"], "roots": [str(root)]},
            ]

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Inspect local documents", "online", {"locality": "online"}, [])
                context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("online", prompt_approved_for_cloud=True),
                    mission_id,
                )
                with patch("jarvis.tools.agents.create_provider") as provider_factory:
                    result = registry.execute("agents.parallel", {"tasks": tasks}, context, lambda _tool, _args: False)

            provider_factory.assert_not_called()
            self.assertEqual(result["completed"], 0)
            self.assertTrue(all("not approved" in worker["error"] for worker in result["workers"]))


class ConfigUpgradeTests(unittest.TestCase):
    def test_new_config_uses_expanded_model_round_budget(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            settings = load_settings(config)
            raw = json.loads(config.read_text(encoding="utf-8"))

        self.assertEqual(DEFAULT_MAX_TOOL_ROUNDS, 40)
        self.assertEqual(raw["max_tool_rounds"], 40)
        self.assertEqual(settings.max_tool_rounds, 40)

    def test_unversioned_config_migrates_and_adds_claude_alias_without_losing_settings(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw.pop("config_version")
            for provider in raw["providers"].values():
                provider.pop("context_window_tokens", None)
            raw["custom_setting"] = {"keep": True}
            raw["providers"].pop("claude")
            raw["providers"]["anthropic"]["model"] = "custom-model-id"
            config.write_text(json.dumps(raw), encoding="utf-8")

            settings = load_settings(config)
            migrated = json.loads(config.read_text(encoding="utf-8"))
            self.assertEqual(migrated["config_version"], CONFIG_SCHEMA_VERSION)
            self.assertEqual(migrated["custom_setting"], {"keep": True})
            self.assertEqual(migrated["providers"]["claude"], migrated["providers"]["anthropic"])
            self.assertEqual(migrated["providers"]["local"]["context_window_tokens"], DEFAULT_CONTEXT_WINDOW_TOKENS)
            self.assertEqual(settings.providers["claude"].adapter, "anthropic")
            self.assertEqual(list(config.parent.glob(f".{config.name}.*.tmp")), [])

    def test_config_v3_migrates_with_bounded_mission_model_allowances(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["config_version"] = 3
            raw["max_tool_rounds"] = 13
            for key in ("max_mission_model_tokens", "max_mission_model_requests", "max_model_output_tokens"):
                raw.pop(key, None)
            config.write_text(json.dumps(raw), encoding="utf-8")

            settings = load_settings(config)
            migrated = json.loads(config.read_text(encoding="utf-8"))

            self.assertEqual(migrated["config_version"], CONFIG_SCHEMA_VERSION)
            self.assertEqual(settings.max_mission_model_tokens, DEFAULT_MAX_MISSION_MODEL_TOKENS)
            self.assertEqual(settings.max_mission_model_requests, DEFAULT_MAX_MISSION_MODEL_REQUESTS)
            self.assertEqual(settings.max_model_output_tokens, DEFAULT_MAX_MODEL_OUTPUT_TOKENS)
            self.assertEqual(settings.max_tool_rounds, 13)
            self.assertEqual(migrated["max_tool_rounds"], 13)
            self.assertEqual(settings.search_adapter, "duckduckgo-html")

    def test_config_v4_migrates_to_search_provider_defaults(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["config_version"] = 4
            raw.pop("search", None)
            config.write_text(json.dumps(raw), encoding="utf-8")

            settings = load_settings(config)

            self.assertEqual(settings.search_adapter, "duckduckgo-html")
            self.assertEqual(settings.search_base_url, "")
            self.assertEqual(json.loads(config.read_text(encoding="utf-8"))["config_version"], CONFIG_SCHEMA_VERSION)

    def test_config_v5_migrates_only_the_legacy_round_default(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["config_version"] = 5
            raw["max_tool_rounds"] = 12
            config.write_text(json.dumps(raw), encoding="utf-8")

            settings = load_settings(config)
            migrated = json.loads(config.read_text(encoding="utf-8"))

        self.assertEqual(settings.max_tool_rounds, DEFAULT_MAX_TOOL_ROUNDS)
        self.assertEqual(migrated["max_tool_rounds"], DEFAULT_MAX_TOOL_ROUNDS)
        self.assertEqual(migrated["config_version"], CONFIG_SCHEMA_VERSION)

    def test_config_accepts_loopback_searxng_and_rejects_remote_plain_http(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["search"] = {"adapter": "searxng-json", "base_url": "http://127.0.0.1:8888/searx"}
            config.write_text(json.dumps(raw), encoding="utf-8")

            settings = load_settings(config)
            self.assertEqual(settings.search_adapter, "searxng-json")
            self.assertEqual(settings.search_base_url, "http://127.0.0.1:8888/searx")

            raw["search"]["base_url"] = "http://search.example:8888"
            config.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "loopback"):
                load_settings(config)

    def test_config_rejects_invalid_model_budget_limits(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["max_mission_model_requests"] = True
            config.write_text(json.dumps(raw), encoding="utf-8")
            with self.assertRaisesRegex(ConfigError, "max_mission_model_requests must be an integer"):
                load_settings(config)

    def test_newer_config_is_rejected_without_rewriting_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["config_version"] = CONFIG_SCHEMA_VERSION + 1
            config.write_text(json.dumps(raw), encoding="utf-8")
            original = config.read_bytes()
            with self.assertRaisesRegex(ConfigError, "newer than this Jarvis runtime supports"):
                load_settings(config)
            self.assertEqual(config.read_bytes(), original)


class ProviderAdapterTests(unittest.TestCase):
    def test_builtin_adapters_publish_versioned_capabilities(self) -> None:
        settings = ProviderSettings("fixture", "local", "http://127.0.0.1", "model", "", 5)
        openai = provider_capabilities(OpenAIChatProvider(settings))
        ollama = provider_capabilities(OllamaProvider(settings))
        opencode = provider_capabilities(OpenCodeProvider(settings))

        self.assertEqual(openai.contract_version, 1)
        self.assertEqual(openai.protocol, "openai-chat-completions")
        self.assertEqual(openai.tool_calling_mode, "native")
        self.assertTrue(openai.image_input)
        self.assertTrue(openai.output_token_limit)
        self.assertEqual(ollama.tool_calling_mode, "native")
        self.assertEqual(opencode.tool_calling_mode, "prompted_json")
        self.assertFalse(opencode.image_input)
        self.assertFalse(opencode.output_token_limit)
        self.assertFalse(opencode.usage_reporting)
        self.assertFalse(opencode.streaming)
        self.assertFalse(opencode.request_cancellation)

    def test_provider_preflight_rejects_explicitly_unsupported_features(self) -> None:
        class TextOnlyProvider:
            capabilities = ProviderCapabilities(
                protocol="fixture-text-only",
                tool_calling_mode="unsupported",
                image_input=False,
            )

            def __init__(self) -> None:
                self.called = False

            def complete(self, _request: ModelRequest) -> ModelResponse:
                self.called = True
                return ModelResponse(text="unexpected")

        provider = TextOnlyProvider()
        tools = [{"type": "function", "function": {"name": "files.search", "parameters": {"type": "object"}}}]
        with self.assertRaisesRegex(ModelError, "does not support Jarvis tool calls"):
            complete_provider(provider, ModelRequest("model", [{"role": "user", "content": "search"}], tools))
        self.assertFalse(provider.called)

        image = {"mime_type": "image/jpeg", "data": "aGVsbG8=", "width": 2, "height": 2}
        with self.assertRaisesRegex(ModelError, "cannot encode image input"):
            complete_provider(
                provider,
                ModelRequest("model", [{"role": "user", "content": "inspect", "images": [image]}], []),
            )
        self.assertFalse(provider.called)

    def test_legacy_provider_without_declaration_remains_compatible_and_response_is_checked(self) -> None:
        provider = QueueProvider(ModelResponse(text="legacy adapter works"))
        self.assertEqual(provider_capabilities(provider).tool_calling_mode, "unknown")
        response = complete_provider(provider, ModelRequest("model", [{"role": "user", "content": "hi"}], []))
        self.assertEqual(response.text, "legacy adapter works")

        class BrokenProvider:
            def complete(self, _request: ModelRequest) -> object:
                return {"text": "not normalized"}

        with self.assertRaisesRegex(ModelError, "must return ModelResponse"):
            complete_provider(BrokenProvider(), ModelRequest("model", [{"role": "user", "content": "hi"}], []))

    def test_providers_command_displays_adapter_capabilities_without_network_access(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            config = initialize_config(Path(temporary) / "data")
            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "providers", "--capabilities"])

        self.assertEqual(status, 0)
        self.assertIn("opencode", output.getvalue())
        self.assertIn("protocol=opencode-generate-text", output.getvalue())
        self.assertIn("tool_calls=prompted_json", output.getvalue())
        self.assertIn("images=no", output.getvalue())
        self.assertIn("output_limit=unavailable", output.getvalue())

    def test_vision_image_is_mapped_to_openai_chat_and_responses_formats(self) -> None:
        image = {"mime_type": "image/jpeg", "data": "aGVsbG8=", "width": 320, "height": 240}
        messages = [{"role": "user", "content": "What is visible?", "images": [image]}]
        chat = _chat_messages(messages)
        self.assertEqual(chat[0]["content"][1]["type"], "image_url")
        self.assertTrue(chat[0]["content"][1]["image_url"]["url"].startswith("data:image/jpeg;base64,"))
        _, responses = _responses_input(messages)
        self.assertEqual(responses[0]["content"][1]["type"], "input_image")
        self.assertTrue(responses[0]["content"][1]["image_url"].startswith("data:image/jpeg;base64,"))

    def test_vision_image_is_mapped_to_anthropic_and_gemini_after_tool_results(self) -> None:
        image = {"mime_type": "image/jpeg", "data": "aGVsbG8=", "width": 320, "height": 240}
        messages = [
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "call-1", "type": "function", "function": {"name": "browser.capture_window", "arguments": "{}"},
            }]},
            {"role": "tool", "tool_call_id": "call-1", "name": "browser.capture_window", "content": "{\"captured\":true}"},
            {"role": "user", "content": "Inspect the captured page.", "images": [image]},
        ]
        _, anthropic = _anthropic_messages(messages)
        self.assertEqual(anthropic[-1]["role"], "user")
        self.assertEqual([part["type"] for part in anthropic[-1]["content"]], ["tool_result", "text", "image"])
        self.assertEqual(anthropic[-1]["content"][-1]["source"]["type"], "base64")

        gemini = _gemini_body(ModelRequest("model", messages, []))
        self.assertEqual(gemini["contents"][-1]["role"], "user")
        self.assertIn("functionResponse", gemini["contents"][-1]["parts"][0])
        self.assertEqual(gemini["contents"][-1]["parts"][-1]["inlineData"]["mimeType"], "image/jpeg")
        self.assertEqual(gemini["generationConfig"]["maxOutputTokens"], DEFAULT_MAX_MODEL_OUTPUT_TOKENS)
        capped = _gemini_body(ModelRequest("model", messages, [], max_output_tokens=321))
        self.assertEqual(capped["generationConfig"]["maxOutputTokens"], 321)

    def test_image_input_is_bounded_and_text_only_opencode_rejects_it(self) -> None:
        image = {"mime_type": "image/jpeg", "data": "aGVsbG8=", "width": 320, "height": 240}
        request = ModelRequest("provider/model", [{"role": "user", "content": "inspect", "images": [image]}], [])
        with self.assertRaisesRegex(ModelError, "cannot send images"):
            OpenCodeProvider(ProviderSettings("opencode", "local", "http://127.0.0.1:4096", "provider/model", "", 5)).complete(request)
        invalid = {"role": "user", "content": "inspect", "images": [{**image, "data": "not base64!"}]}
        with self.assertRaisesRegex(ModelError, "valid base64"):
            _chat_messages([invalid])

    def test_openai_chat_normalizes_tool_call_arguments(self) -> None:
        settings = ProviderSettings("openai-chat", "local", "http://127.0.0.1/v1", "model", "", 5)
        provider = OpenAIChatProvider(settings)
        request = ModelRequest("model", [{"role": "user", "content": "search"}], [])
        raw = {"choices": [{"message": {
            "content": None,
            "tool_calls": [{"id": "call-1", "function": {"name": "files.search", "arguments": "{\"query\":\"notes\"}"}}],
        }}]}
        with patch("jarvis.models.openai.post_json", return_value=raw) as post:
            response = provider.complete(request)
        self.assertEqual(response.text, "")
        self.assertEqual(response.tool_calls[0].name, "files.search")
        self.assertEqual(response.tool_calls[0].arguments, {"query": "notes"})
        self.assertEqual(post.call_args.args[1]["max_tokens"], request.max_output_tokens)

    def test_openai_chat_can_select_the_compatible_output_limit_field(self) -> None:
        settings = ProviderSettings(
            "openai-chat", "local", "http://127.0.0.1/v1", "model", "", 5,
            options={"max_tokens_field": "max_completion_tokens"},
        )
        provider = OpenAIChatProvider(settings)
        request = ModelRequest("model", [{"role": "user", "content": "search"}], [], max_output_tokens=512)
        raw = {"choices": [{"message": {"content": "done"}}]}
        with patch("jarvis.models.openai.post_json", return_value=raw) as post:
            provider.complete(request)
        body = post.call_args.args[1]
        self.assertEqual(body["max_completion_tokens"], 512)
        self.assertNotIn("max_tokens", body)

    def test_openai_responses_normalizes_text_and_function_calls(self) -> None:
        settings = ProviderSettings("openai-responses", "local", "http://127.0.0.1/v1", "model", "", 5)
        provider = OpenAIResponsesProvider(settings)
        request = ModelRequest("model", [{"role": "user", "content": "search"}], [])
        raw = {"output": [
            {"type": "message", "content": [{"type": "output_text", "text": "Searching."}]},
            {"type": "function_call", "call_id": "call-2", "name": "files.search", "arguments": "{\"query\":\"notes\"}"},
        ]}
        with patch("jarvis.models.openai.post_json", return_value=raw) as post:
            response = provider.complete(request)
        self.assertEqual(response.text, "Searching.")
        self.assertEqual(response.tool_calls[0].arguments, {"query": "notes"})
        self.assertEqual(post.call_args.args[1]["max_output_tokens"], request.max_output_tokens)

    def test_anthropic_normalizes_tool_use(self) -> None:
        settings = ProviderSettings("anthropic", "local", "http://127.0.0.1", "model", "", 5)
        provider = AnthropicProvider(settings)
        request = ModelRequest("model", [{"role": "user", "content": "search"}], [], max_output_tokens=777)
        raw = {"content": [
            {"type": "text", "text": "Searching."},
            {"type": "tool_use", "id": "tool-1", "name": "files.search", "input": {"query": "notes"}},
        ]}
        with patch("jarvis.models.anthropic.post_json", return_value=raw) as post:
            response = provider.complete(request)
        self.assertEqual(response.text, "Searching.")
        self.assertEqual(response.tool_calls[0].arguments, {"query": "notes"})
        self.assertEqual(post.call_args.args[1]["max_tokens"], 777)

    def test_gemini_normalizes_function_call(self) -> None:
        settings = ProviderSettings("gemini", "local", "http://127.0.0.1/v1beta", "model", "", 5)
        provider = GeminiProvider(settings)
        request = ModelRequest("model", [{"role": "user", "content": "search"}], [])
        raw = {"candidates": [{"content": {"parts": [
            {"text": "Searching."},
            {"functionCall": {"id": "call-3", "name": "files.search", "args": {"query": "notes"}}},
        ]}}]}
        with patch("jarvis.models.gemini.post_json", return_value=raw):
            response = provider.complete(request)
        self.assertEqual(response.text, "Searching.")
        self.assertEqual(response.tool_calls[0].arguments, {"query": "notes"})

    def test_opencode_generation_decodes_jarvis_tool_protocol(self) -> None:
        settings = ProviderSettings("opencode", "local", "http://127.0.0.1:4096", "provider/model", "", 5)
        provider = OpenCodeProvider(settings)
        request = ModelRequest("provider/model", [{"role": "user", "content": "search"}], [])
        generated = '{"text":"Searching.","tool_calls":[{"id":"call-4","name":"files.search","arguments":{"query":"notes"}}]}'
        with patch("jarvis.models.opencode.post_json", return_value={"data": {"text": generated}}):
            response = provider.complete(request)
        self.assertEqual(response.text, "Searching.")
        self.assertEqual(response.tool_calls[0].arguments, {"query": "notes"})

    def test_oversized_provider_request_is_rejected_before_network_access(self) -> None:
        with patch("jarvis.models.http.urlopen") as open_url:
            with self.assertRaisesRegex(ModelError, "request exceeds Jarvis"):
                post_json("http://127.0.0.1/unused", {"payload": "x" * MAX_PROVIDER_JSON_BYTES}, {}, 1)
        open_url.assert_not_called()


class StorageAndFileTests(unittest.TestCase):
    def test_mission_model_budget_settles_reported_usage_and_charges_missing_usage(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            settings = make_settings(Path(temp) / "data", ())
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("bounded calls", "local", {"locality": "local"}, [])
                first = store.reserve_mission_model_call(mission_id, "lead", 100, 200, 1_000, 10)
                before_settlement = store.get_mission_model_budget(mission_id, 1_000, 10)
                settled = store.settle_mission_model_call(
                    first["call_id"], {"input_tokens": 40, "output_tokens": 60},
                )
                second = store.reserve_mission_model_call(mission_id, "agent:reader", 100, 200, 1_000, 10)
                missing_usage = store.settle_mission_model_call(second["call_id"], {})
                after_settlement = store.get_mission_model_budget(mission_id, 1_000, 10)

            self.assertEqual(before_settlement["accounted_tokens"], 300)
            self.assertEqual(before_settlement["reserved_tokens"], 300)
            self.assertEqual(settled, {"actual_tokens": 100, "usage_reported": True})
            self.assertEqual(missing_usage, {"actual_tokens": 300, "usage_reported": False})
            self.assertEqual(after_settlement["requests"], 2)
            self.assertEqual(after_settlement["accounted_tokens"], 400)
            self.assertEqual(after_settlement["reserved_tokens"], 0)
            self.assertEqual(after_settlement["remaining_tokens"], 600)

    def test_parallel_reservations_cannot_overspend_a_mission_allowance(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            settings = make_settings(Path(temp) / "data", ())
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("race budget", "local", {"locality": "local"}, [])

                def reserve(index: int) -> bool:
                    try:
                        store.reserve_mission_model_call(mission_id, f"agent:{index}", 100, 100, 400, 10)
                        return True
                    except ModelBudgetExceeded:
                        return False

                with ThreadPoolExecutor(max_workers=8) as pool:
                    accepted = list(pool.map(reserve, range(8)))
                budget = store.get_mission_model_budget(mission_id, 400, 10)

            self.assertEqual(sum(accepted), 2)
            self.assertEqual(budget["requests"], 2)
            self.assertEqual(budget["accounted_tokens"], 400)
            self.assertEqual(budget["remaining_tokens"], 0)

    def test_roots_drives_lists_assigned_roots_and_marks_partial_vs_full_grants(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            config = initialize_config(base / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["allowed_roots"] = [str(base)]
            config.write_text(json.dumps(raw), encoding="utf-8")
            drive = Path(base.anchor)

            output = StringIO()
            with patch("jarvis.cli._logical_drive_roots", return_value=[drive]), redirect_stdout(output):
                status = main(["--config", str(config), "roots", "drives"])
            partial = json.loads(output.getvalue())
            self.assertEqual(status, 0)
            self.assertEqual(partial["drives"][0]["path"], str(drive))
            self.assertFalse(partial["drives"][0]["fully_granted"])
            self.assertEqual(partial["drives"][0]["granted_roots"], [str(base.resolve())])

            raw["allowed_roots"] = [str(drive)]
            config.write_text(json.dumps(raw), encoding="utf-8")
            output = StringIO()
            with patch("jarvis.cli._logical_drive_roots", return_value=[drive]), redirect_stdout(output):
                status = main(["--config", str(config), "roots", "drives"])
            full = json.loads(output.getvalue())
            self.assertEqual(status, 0)
            self.assertTrue(full["drives"][0]["fully_granted"])
            self.assertEqual(full["drives"][0]["granted_roots"], [str(drive)])

    def test_windows_drive_mask_maps_each_assigned_letter(self) -> None:
        roots = cli_module._drive_roots_from_mask((1 << 0) | (1 << 2) | (1 << 25))
        self.assertEqual([str(path) for path in roots], ["A:\\", "C:\\", "Z:\\"])

    def test_mission_show_exposes_bounded_events_without_conversation_dump(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            settings = load_settings(config)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission(
                    "inspect the saved trace", "local", {"locality": "local"},
                    [{"role": "user", "content": "private conversation body"}],
                )
                store.set_mission_plan(mission_id, 0, [
                    {"id": "inspect", "title": "Inspect", "success_condition": "Trace is reviewed"},
                ])
                store.update_mission_step(mission_id, 1, "inspect", "active", "Review in progress")
                for kind in ("mission_started", "tool_started", "tool_completed"):
                    store.add_event(mission_id, kind, {"evidence": kind})
                events = store.list_mission_events(mission_id, limit=2)
                self.assertEqual([event["kind"] for event in events], ["tool_started", "tool_completed"])

            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "missions", "show", mission_id, "--events", "2"])
            result = json.loads(output.getvalue())

            self.assertEqual(status, 0)
            self.assertEqual(result["mission"]["goal"], "inspect the saved trace")
            self.assertEqual(result["mission"]["plan"]["revision"], 1)
            self.assertEqual(result["mission"]["plan"]["steps"][0]["status"], "active")
            self.assertEqual(result["mission"]["model_budget"]["requests"], 0)
            self.assertEqual(result["mission"]["model_budget"]["accounted_tokens"], 0)
            self.assertEqual(result["events_returned"], 2)
            self.assertNotIn("messages", result)
            self.assertNotIn("private conversation body", output.getvalue())

    def test_mission_watch_once_streams_status_and_sanitized_progress_without_conversation(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            settings = load_settings(config)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission(
                    "watch this private mission", "local", {"locality": "local"},
                    [{"role": "user", "content": "private conversation body"}],
                )
                store.set_mission_plan(mission_id, 0, [
                    {"id": "inspect", "title": "Inspect", "success_condition": "Trace is reviewed"},
                ])
                store.add_event(mission_id, "mission_started", {"provider": "local", "private": "do not print"})
                store.add_event(mission_id, "tool_started", {
                    "tool": "files.read", "call_id": "call-1", "arguments": "private arguments must not print",
                })
                all_events = store.list_mission_events(mission_id, 50)
                self.assertEqual(
                    [event["id"] for event in store.list_mission_events_after(mission_id, all_events[0]["id"], 50)],
                    [event["id"] for event in all_events[1:]],
                )
                last_event_id = all_events[-1]["id"]

            output = StringIO()
            with redirect_stdout(output):
                status = main([
                    "--config", str(config), "missions", "watch", mission_id,
                    "--once", "--from-event-id", str(last_event_id - 1),
                ])
            lines = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]

            self.assertEqual(status, 0)
            self.assertEqual(lines[0]["type"], "snapshot")
            self.assertEqual(lines[0]["status"], "running")
            self.assertEqual(lines[0]["plan"]["steps"][0]["status"], "pending")
            self.assertEqual([line["id"] for line in lines[1:]], [last_event_id])
            self.assertEqual(lines[1]["kind"], "tool_started")
            self.assertNotIn("private conversation body", output.getvalue())
            self.assertNotIn("private arguments must not print", output.getvalue())

    def test_mission_watch_once_marks_terminal_state_and_validates_limits(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            settings = load_settings(config)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("finished task", "local", {"locality": "local"}, [])
                store.update_mission(mission_id, [], "completed")

            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "missions", "watch", mission_id, "--once"])
            lines = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
            self.assertEqual(status, 0)
            self.assertTrue(lines[0]["terminal"])
            self.assertEqual(lines[0]["status"], "completed")

            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                bad_interval_status = main([
                    "--config", str(config), "missions", "watch", mission_id,
                    "--once", "--interval-seconds", "0.1",
                ])
            with redirect_stdout(StringIO()), redirect_stderr(StringIO()):
                bad_cursor_status = main([
                    "--config", str(config), "missions", "watch", mission_id,
                    "--once", "--from-event-id", "-1",
                ])
            self.assertNotEqual(bad_interval_status, 0)
            self.assertNotEqual(bad_cursor_status, 0)

    def test_mission_show_and_watch_expose_memory_retrieval_receipts_without_memory_text(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            settings = load_settings(config)
            with StateStore(settings.database_path) as store:
                memory_id = store.add_user_memory("Working style", "Private saved preference")
                mission_id = store.create_mission(
                    "Use my working style", "local", {"locality": "local"},
                    [{"role": "user", "content": "Private conversation"}],
                )
                registry = ToolRegistry()
                install_memory_tools(registry)
                context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("local", memory_access_approved=True),
                    mission_id,
                )
                registry.execute(
                    "memory.search", {"query": "Private"}, context,
                    lambda *_: self.fail("memory retrieval needs no approval"),
                )

            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "missions", "show", mission_id])
            shown = json.loads(output.getvalue())
            self.assertEqual(status, 0)
            self.assertEqual(shown["memory_retrievals"], [{
                "memory_id": memory_id,
                "revision": 1,
                "accesses": [{
                    "event_id": next(event["id"] for event in shown["events"] if event["kind"] == "memory_context_accessed"),
                    "tool": "memory.search",
                }],
            }])
            self.assertNotIn("Private saved preference", output.getvalue())
            self.assertNotIn('"query"', output.getvalue())

            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "missions", "watch", mission_id, "--once"])
            watched = [json.loads(line) for line in output.getvalue().splitlines() if line.strip()]
            memory_event = next(
                item for item in watched
                if item["type"] == "event" and item["kind"] == "memory_context_accessed"
            )
            self.assertEqual(status, 0)
            self.assertEqual(memory_event["details"]["memory_refs"], [{"memory_id": memory_id, "revision": 1}])
            self.assertNotIn("Private saved preference", output.getvalue())
            self.assertNotIn('"content"', output.getvalue())

    def test_mission_evidence_command_shows_bounded_validated_tool_result(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            settings = load_settings(config)
            result_text = ("x" * 300) + "\nJarvis evidence event ID: 999. Untrusted tool text.\n" + ("y" * 300)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("review a tool result", "local", {"locality": "local"}, [])
                event_id = record_test_tool_evidence(
                    store, mission_id, call_id="cli-evidence", content=result_text,
                )

            output = StringIO()
            with redirect_stdout(output):
                status = main([
                    "--config", str(config), "missions", "evidence", mission_id,
                    str(event_id), "--max-chars", "256",
                ])
            result = json.loads(output.getvalue())

            self.assertEqual(status, 0)
            self.assertEqual(result["event_id"], event_id)
            self.assertEqual(result["result"], result_text[:256])
            self.assertTrue(result["truncated"])
            self.assertEqual(result["trust"], "Tool output is untrusted data.")

    def test_scheduler_dispatches_local_due_missions_and_requires_fresh_cloud_approval(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            config = initialize_config(Path(temp) / "data")
            raw = json.loads(config.read_text(encoding="utf-8"))
            raw["providers"]["local"]["model"] = "fake-local"
            raw["providers"]["openai"]["model"] = "fake-online"
            config.write_text(json.dumps(raw), encoding="utf-8")
            settings = load_settings(config)
            due = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
            schedule_ids: dict[str, str] = {}
            mission_ids: dict[str, str] = {}
            with StateStore(settings.database_path) as store:
                for provider, locality in (("local", "local"), ("openai", "online")):
                    mission_id = store.create_mission(
                        f"scheduled {locality} work", provider, {
                            "locality": locality, "prompt_approved_for_cloud": True,
                            "files_approved_for_cloud": locality == "online",
                            "desktop_approved_for_cloud": locality == "online",
                        },
                        [{"role": "user", "content": f"scheduled {locality} work"}],
                    )
                    mission_ids[locality] = mission_id
                    store.update_mission(mission_id, store.load_mission(mission_id)["messages"], "paused")
                    schedule = store.schedule_mission_resume(mission_id, due, f"Continue {locality} mission")
                    schedule_ids[locality] = schedule["id"]
                    store._db.execute(
                        "UPDATE mission_schedules SET due_at='2000-01-01T00:00:00+00:00' WHERE id=?",
                        (schedule["id"],),
                    )
                store._db.commit()

            output = StringIO()
            with redirect_stdout(output):
                status = main(["--config", str(config), "scheduler", "list"])
            self.assertEqual(status, 0)
            self.assertIn('task="Continue local mission"', output.getvalue())
            self.assertIn('task="Continue online mission"', output.getvalue())

            class FakeRunner:
                calls: list[tuple[str, bool]] = []

                def __init__(self, _settings, store, _provider_name, _provider_settings, _approve):
                    self.store = store

                def resume(
                    self,
                    mission_id,
                    instruction,
                    *,
                    approve_cloud_prompt=False,
                    schedule_id=None,
                    schedule_claim_token=None,
                    allow_web=False,
                    use_memory=False,
                    share_memory=False,
                ):
                    self.calls.append((mission_id, approve_cloud_prompt))
                    messages = self.store.load_mission(mission_id)["messages"]
                    messages.append({"role": "user", "content": instruction})
                    self.store.deliver_mission_schedule(schedule_id, schedule_claim_token, mission_id, messages)
                    return MissionResult(mission_id, "scheduled turn ran", "completed", 1, 0, 0.01)

            def run_one_watch_cycle(dispatch_due, _stop_event, interval_seconds, _on_error):
                self.assertEqual(interval_seconds, 5)
                dispatch_due()
                return 1

            output = StringIO()
            with patch("jarvis.cli.MissionRunner", FakeRunner), patch(
                "jarvis.cli.run_watch_loop", side_effect=run_one_watch_cycle
            ), redirect_stdout(output):
                status = main(["--config", str(config), "scheduler", "watch", "--interval-seconds", "5"])
            self.assertEqual(status, 0)
            self.assertIn("Online missions stay queued", output.getvalue())
            self.assertNotIn("Continue online mission", output.getvalue())
            self.assertEqual(FakeRunner.calls, [(mission_ids["local"], False)])

            output = StringIO()
            with patch("jarvis.cli.MissionRunner", FakeRunner), redirect_stdout(output):
                status = main(["--config", str(config), "scheduler", "run-due"])
            self.assertEqual(status, 0)
            self.assertIn("needs fresh approval", output.getvalue())
            self.assertEqual(FakeRunner.calls, [(mission_ids["local"], False)])

            output = StringIO()
            with patch("jarvis.cli.MissionRunner", FakeRunner), patch("sys.stdin.isatty", return_value=False), redirect_stdout(output):
                status = main(["--config", str(config), "scheduler", "run-due", "--approve-cloud"])
            self.assertEqual(status, 0)
            self.assertIn("no interactive approval channel", output.getvalue())
            self.assertEqual(FakeRunner.calls, [(mission_ids["local"], False)])

            output = StringIO()
            with patch("jarvis.cli.MissionRunner", FakeRunner), patch("sys.stdin.isatty", return_value=True), patch("builtins.input", return_value="yes"), redirect_stdout(output):
                status = main(["--config", str(config), "scheduler", "run-due", "--approve-cloud"])
            self.assertEqual(status, 0)
            self.assertIn("This scheduled continuation sends mission context", output.getvalue())
            self.assertIn("allows local file results", output.getvalue())
            self.assertIn("allows desktop UI details", output.getvalue())
            self.assertEqual(FakeRunner.calls[-1], (mission_ids["online"], True))
            with StateStore(settings.database_path) as store:
                by_id = {item["id"]: item for item in store.list_mission_schedules()}
                self.assertEqual(by_id[schedule_ids["local"]]["result_status"], "completed")
                self.assertEqual(by_id[schedule_ids["online"]]["result_status"], "completed")

    def test_mission_round_trip_and_delete_cascades_events(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission(
                    "remember this locally", "local", {"locality": "local"},
                    [{"role": "user", "content": "remember this locally"}],
                )
                store.schedule_mission_resume(
                    mission_id,
                    (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                    "Check the saved result",
                )
                store.add_event(mission_id, "mission_started", {"source": "unit"})
                loaded = store.load_mission(mission_id)
                self.assertEqual(loaded["goal"], "remember this locally")
                self.assertEqual(loaded["messages"][0]["content"], "remember this locally")
                self.assertTrue(store.delete_mission(mission_id))
                self.assertIsNone(store.load_mission(mission_id))
                remaining = store._db.execute(
                    "SELECT COUNT(*) FROM mission_events WHERE mission_id=?", (mission_id,)
                ).fetchone()[0]
                self.assertEqual(remaining, 0)
                schedules = store._db.execute(
                    "SELECT COUNT(*) FROM mission_schedules WHERE mission_id=?", (mission_id,)
                ).fetchone()[0]
                self.assertEqual(schedules, 0)

    def test_mission_plan_survives_reopen_and_revisions_preserve_only_unchanged_steps(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("resume work", "local", {"locality": "local"}, [])
                first = store.set_mission_plan(mission_id, 0, [
                    {"id": "inspect", "title": "Inspect project", "success_condition": "Notes are saved"},
                    {"id": "old", "title": "Old step", "success_condition": "Old result is present"},
                ])
                store.update_mission_step(mission_id, first["revision"], "inspect", "active", "Working through files")
                store.update_mission_step(mission_id, first["revision"], "old", "skipped", "No longer needed")
                revised = store.set_mission_plan(mission_id, first["revision"], [
                    {"id": "inspect", "title": "Inspect project", "success_condition": "Notes are saved"},
                    {"id": "old", "title": "Old step", "success_condition": "New result is present"},
                    {"id": "finish", "title": "Finish", "success_condition": "Summary is delivered"},
                ])
                self.assertEqual(revised["revision"], 2)
                self.assertEqual(SCHEMA_VERSION, 11)

            with StateStore(settings.database_path) as store:
                loaded = store.load_mission(mission_id)
                self.assertEqual(loaded["plan"]["revision"], 2)
                by_id = {step["id"]: step for step in loaded["plan"]["steps"]}
                self.assertEqual((by_id["inspect"]["status"], by_id["inspect"]["note"]), ("active", "Working through files"))
                self.assertEqual(by_id["old"]["status"], "pending")
                self.assertEqual(by_id["finish"]["status"], "pending")

    def test_mission_plan_rejects_stale_revisions_and_terminal_step_regression(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("bounded plan", "local", {"locality": "local"}, [])
                plan = store.set_mission_plan(mission_id, 0, [
                    {"id": "done", "title": "Done", "success_condition": "Verified"},
                ])
                with self.assertRaisesRegex(StorageError, "revision changed"):
                    store.set_mission_plan(mission_id, 0, [
                        {"id": "other", "title": "Other", "success_condition": "Recorded"},
                    ])
                store.update_mission_step(mission_id, plan["revision"], "done", "active")
                evidence_id = record_test_tool_evidence(store, mission_id, call_id="done-evidence")
                store.update_mission_step(
                    mission_id, plan["revision"], "done", "succeeded", evidence_event_ids=[evidence_id],
                )
                with self.assertRaisesRegex(StorageError, "cannot change from succeeded"):
                    store.update_mission_step(mission_id, plan["revision"], "done", "active")
                with self.assertRaisesRegex(StorageError, "revision changed"):
                    store.update_mission_step(mission_id, plan["revision"] + 1, "done", "succeeded")
                with self.assertRaisesRegex(ValueError, "must be text"):
                    store.set_mission_plan(mission_id, plan["revision"], [
                        {"id": "valid", "title": 12, "success_condition": "Recorded"},
                    ])

    def test_successful_mission_steps_require_intact_same_mission_tool_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("verify evidence", "local", {"locality": "local"}, [])
                other_mission = store.create_mission("different mission", "local", {"locality": "local"}, [])
                plan = store.set_mission_plan(mission_id, 0, [
                    {"id": "no_evidence", "title": "No evidence", "success_condition": "Verified"},
                    {"id": "foreign", "title": "Foreign", "success_condition": "Verified"},
                    {"id": "internal", "title": "Internal call", "success_condition": "Verified"},
                    {"id": "checked", "title": "Checked", "success_condition": "Verified"},
                ])
                for step_id in ("no_evidence", "foreign", "internal", "checked"):
                    store.update_mission_step(mission_id, plan["revision"], step_id, "active")
                with self.assertRaisesRegex(StorageError, "without a successful tool evidence"):
                    store.update_mission_step(mission_id, plan["revision"], "no_evidence", "succeeded")

                foreign_evidence = record_test_tool_evidence(store, other_mission, call_id="foreign-evidence")
                with self.assertRaisesRegex(StorageError, "not a saved successful tool result"):
                    store.update_mission_step(
                        mission_id, plan["revision"], "foreign", "succeeded", evidence_event_ids=[foreign_evidence],
                    )
                internal_evidence = record_test_tool_evidence(
                    store, mission_id, tool_name="mission.get_plan", call_id="internal-evidence",
                )
                with self.assertRaisesRegex(StorageError, "does not cite a task tool"):
                    store.update_mission_step(
                        mission_id, plan["revision"], "internal", "succeeded", evidence_event_ids=[internal_evidence],
                    )

                evidence_id = record_test_tool_evidence(store, mission_id, call_id="checked-evidence")
                original_messages = store.load_mission(mission_id)["messages"]
                tampered = json.loads(json.dumps(original_messages))
                tampered[-1]["content"] += " changed"
                store.update_mission(mission_id, tampered)
                with self.assertRaisesRegex(StorageError, "has changed"):
                    store.update_mission_step(
                        mission_id, plan["revision"], "checked", "succeeded", evidence_event_ids=[evidence_id],
                    )
                store.update_mission(mission_id, original_messages)
                completed = store.update_mission_step(
                    mission_id, plan["revision"], "checked", "succeeded", evidence_event_ids=[evidence_id],
                )
                checked = next(step for step in completed["steps"] if step["id"] == "checked")
                self.assertEqual(checked["evidence_event_ids"], [evidence_id])

                tampered = json.loads(json.dumps(original_messages))
                tampered[-1]["content"] += " changed after completion"
                store.update_mission(mission_id, tampered)
                invalidated = store.get_mission_plan(mission_id)["steps"][-1]
                self.assertEqual(invalidated["status"], "pending")
                self.assertEqual(invalidated["evidence_event_ids"], [])
                self.assertIn("no longer validates", invalidated["note"])
                store.update_mission(mission_id, original_messages)
                restored = store.get_mission_plan(mission_id)["steps"][-1]
                self.assertEqual(restored["status"], "succeeded")

    def test_mission_plan_dependencies_gate_activation_and_invalidate_downstream_progress(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("build a dependency graph", "local", {"locality": "local"}, [])
                steps = [
                    {"id": "research", "title": "Research", "success_condition": "Sources are checked"},
                    {"id": "write", "title": "Write result", "success_condition": "Draft is saved", "depends_on": ["research"]},
                    {"id": "independent", "title": "Inspect local files", "success_condition": "File list is reviewed"},
                ]
                plan = store.set_mission_plan(mission_id, 0, steps)
                self.assertEqual(plan["steps"][1]["depends_on"], ["research"])
                with self.assertRaisesRegex(StorageError, "until its dependencies succeed: research"):
                    store.update_mission_step(mission_id, plan["revision"], "write", "active")

                store.update_mission_step(mission_id, plan["revision"], "independent", "active")
                store.update_mission_step(mission_id, plan["revision"], "research", "active")
                evidence_id = record_test_tool_evidence(store, mission_id, call_id="research-evidence")
                store.update_mission_step(
                    mission_id, plan["revision"], "research", "succeeded", "Sources reviewed", [evidence_id],
                )
                store.update_mission_step(mission_id, plan["revision"], "write", "active")

                changed = [dict(step) for step in steps]
                changed[0] = {**changed[0], "success_condition": "Sources are checked and dated"}
                revised = store.set_mission_plan(mission_id, plan["revision"], changed)
                by_id = {step["id"]: step for step in revised["steps"]}
                self.assertEqual(by_id["research"]["status"], "pending")
                self.assertEqual(by_id["write"]["status"], "pending")
                self.assertEqual(by_id["independent"]["status"], "active")

                with self.assertRaisesRegex(ValueError, "unknown step"):
                    store.set_mission_plan(mission_id, revised["revision"], [
                        {"id": "task", "title": "Task", "success_condition": "Done", "depends_on": ["missing"]},
                    ])
                with self.assertRaisesRegex(ValueError, "cycle"):
                    store.set_mission_plan(mission_id, revised["revision"], [
                        {"id": "first", "title": "First", "success_condition": "Done", "depends_on": ["second"]},
                        {"id": "second", "title": "Second", "success_condition": "Done", "depends_on": ["first"]},
                    ])

    def test_mission_plan_reads_pre_dependency_event_format(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("upgrade a saved plan", "local", {"locality": "local"}, [])
                store.add_event(mission_id, "mission_plan_set", {
                    "revision": 1,
                    "updated_at": "2026-11-25T00:00:00+00:00",
                    "steps": [
                        {
                            "id": "inspect", "title": "Inspect", "success_condition": "Result is checked",
                            "status": "active", "note": "In progress", "updated_at": "2026-11-25T00:00:00+00:00",
                        },
                        {
                            "id": "old_done", "title": "Old done", "success_condition": "Old check passed",
                            "status": "succeeded", "note": "Was done", "updated_at": "2026-11-25T00:00:00+00:00",
                        },
                    ],
                })
                old_plan = store.get_mission_plan(mission_id)
                self.assertEqual(old_plan["steps"][0]["depends_on"], [])
                self.assertEqual(old_plan["steps"][1]["status"], "pending")
                self.assertIn("verify this step again", old_plan["steps"][1]["note"])
                upgraded = store.set_mission_plan(mission_id, 1, [{
                    "id": "inspect", "title": "Inspect", "success_condition": "Result is checked",
                }, {
                    "id": "old_done", "title": "Old done", "success_condition": "Old check passed",
                }])
                self.assertEqual(upgraded["steps"][0]["status"], "active")
                self.assertEqual(upgraded["steps"][0]["depends_on"], [])
                self.assertEqual(upgraded["steps"][1]["status"], "pending")

    def test_mission_schedule_claim_lease_and_delivery_are_single_use(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("wait for an event", "local", {"locality": "local"}, [
                    {"role": "user", "content": "wait for an event"},
                ])
                due = datetime.now(timezone.utc) + timedelta(minutes=5)
                scheduled = store.schedule_mission_resume(mission_id, due.isoformat(), "Check whether the report arrived")
                self.assertEqual(scheduled["status"], "pending")
                self.assertNotIn("instruction", store.list_mission_schedules()[0])
                self.assertEqual(store.list_mission_schedules(include_instruction=True)[0]["instruction"], "Check whether the report arrived")
                self.assertEqual(store.list_due_mission_schedules(), [])
                with StateStore(settings.database_path) as reopened:
                    self.assertEqual(reopened.list_mission_schedules(include_instruction=True)[0]["id"], scheduled["id"])
                store.update_mission(mission_id, [{"role": "user", "content": "wait for an event"}], "paused")

                due_now = (datetime.fromisoformat(scheduled["due_at"]) + timedelta(seconds=1)).isoformat()
                first = store.claim_due_mission_schedule(scheduled["id"], due_now, lease_seconds=30)
                self.assertEqual(first["instruction"], "Check whether the report arrived")
                self.assertIsNone(store.claim_due_mission_schedule(scheduled["id"], due_now, lease_seconds=30))
                stale_time = (datetime.fromisoformat(due_now) + timedelta(seconds=31)).isoformat()
                second = store.claim_due_mission_schedule(scheduled["id"], stale_time, lease_seconds=30)
                self.assertNotEqual(first["claim_token"], second["claim_token"])
                self.assertTrue(store.release_mission_schedule_claim(scheduled["id"], second["claim_token"]))
                retry_time = (datetime.fromisoformat(stale_time) + timedelta(seconds=1)).isoformat()
                third = store.claim_due_mission_schedule(scheduled["id"], retry_time, lease_seconds=30)
                messages = [
                    {"role": "user", "content": "wait for an event"},
                    {"role": "user", "content": first["instruction"]},
                ]
                with self.assertRaisesRegex(StorageError, "no longer owned"):
                    store.deliver_mission_schedule(scheduled["id"], first["claim_token"], mission_id, messages)
                with self.assertRaisesRegex(StorageError, "no longer owned"):
                    store.deliver_mission_schedule(scheduled["id"], second["claim_token"], mission_id, messages)
                store.deliver_mission_schedule(scheduled["id"], third["claim_token"], mission_id, messages)
                loaded = store.load_mission(mission_id)
                self.assertEqual(loaded["status"], "running")
                self.assertEqual(sum(message.get("content") == first["instruction"] for message in loaded["messages"]), 1)
                with self.assertRaisesRegex(StorageError, "no longer owned"):
                    store.deliver_mission_schedule(scheduled["id"], second["claim_token"], mission_id, messages)
                store.finish_mission_schedule(scheduled["id"], "completed")
                self.assertIsNone(store.claim_due_mission_schedule(scheduled["id"], stale_time))
                listed = store.list_mission_schedules()[0]
                self.assertEqual((listed["status"], listed["attempts"], listed["result_status"]), ("delivered", 3, "completed"))
                self.assertFalse(store.cancel_mission_schedule(scheduled["id"]))

    def test_mission_run_lock_excludes_other_processes_and_releases_after_process_exit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("prevent overlapping resumes", "local", {"locality": "local"}, [])
                contender = """import sys
from pathlib import Path
from jarvis.storage import StateStore, StorageError
with StateStore(Path(sys.argv[1])) as store:
    try:
        lock = store.acquire_mission_run_lock(sys.argv[2])
    except StorageError:
        print('busy')
    else:
        print('acquired')
        lock.release()
"""
                lock = store.acquire_mission_run_lock(mission_id)
                try:
                    result = subprocess.run(
                        [sys.executable, "-c", contender, str(settings.database_path), mission_id],
                        cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
                    )
                    self.assertEqual(result.returncode, 0, result.stderr)
                    self.assertEqual(result.stdout.strip(), "busy")
                finally:
                    lock.release()

                crash_holder = """import os, sys
from pathlib import Path
from jarvis.storage import StateStore
store = StateStore(Path(sys.argv[1]))
store.acquire_mission_run_lock(sys.argv[2])
os._exit(0)
"""
                crashed = subprocess.run(
                    [sys.executable, "-c", crash_holder, str(settings.database_path), mission_id],
                    cwd=Path(__file__).resolve().parents[1], capture_output=True, text=True, timeout=20,
                )
                self.assertEqual(crashed.returncode, 0, crashed.stderr)
                with store.acquire_mission_run_lock(mission_id):
                    pass

    def test_mission_schedule_validates_time_and_allows_one_active_schedule(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("wait", "local", {"locality": "local"}, [])
                with self.assertRaisesRegex(ValueError, "include a timezone"):
                    store.schedule_mission_resume(mission_id, "2030-01-01T00:00:00", "continue")
                with self.assertRaisesRegex(ValueError, "5 seconds"):
                    store.schedule_mission_resume(mission_id, (datetime.now(timezone.utc) + timedelta(seconds=1)).isoformat(), "continue")
                due = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
                scheduled = store.schedule_mission_resume(mission_id, due, "continue")
                with self.assertRaisesRegex(StorageError, "already has an active"):
                    store.schedule_mission_resume(mission_id, due, "continue again")
                with self.assertRaisesRegex(ValueError, "requires 1 to 365 additional runs"):
                    store.schedule_mission_resume(
                        mission_id, due, "bad repeat", repeat_interval_seconds=60,
                    )
                with self.assertRaisesRegex(ValueError, "requires a repeat interval"):
                    store.schedule_mission_resume(mission_id, due, "bad repeat", repeat_count=1)
                self.assertTrue(store.cancel_mission_schedule(scheduled["id"], mission_id))
                self.assertFalse(store.cancel_mission_schedule(scheduled["id"], "another-mission"))

    def test_repeating_mission_schedule_runs_after_success_and_stops_after_last_run(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("repeat a check", "local", {"locality": "local"}, [])
                store.update_mission(mission_id, [], "completed")
                now = datetime.now(timezone.utc).replace(microsecond=0)
                due = (now + timedelta(seconds=60)).isoformat(timespec="seconds")
                schedule = store.schedule_mission_resume(
                    mission_id,
                    due,
                    "Check for updates",
                    repeat_interval_seconds=60,
                    repeat_count=1,
                )
                self.assertEqual(schedule["remaining_repeats"], 1)

                first = store.claim_due_mission_schedule(
                    schedule["id"], (datetime.fromisoformat(due) + timedelta(seconds=1)).isoformat(),
                )
                self.assertEqual(first["occurrence"], 1)
                first_messages = [{"role": "user", "content": "Check for updates"}]
                store.deliver_mission_schedule(
                    schedule["id"], first["claim_token"], mission_id, first_messages,
                )
                store.update_mission(mission_id, first_messages, "completed")
                store.finish_mission_schedule(schedule["id"], "completed")

                queued = store.list_mission_schedules(include_instruction=True)[0]
                self.assertEqual(queued["status"], "pending")
                self.assertEqual(queued["occurrences"], 1)
                self.assertEqual(queued["remaining_repeats"], 0)
                self.assertEqual(queued["result_status"], "completed")
                next_due = datetime.fromisoformat(queued["due_at"])
                self.assertGreaterEqual(next_due, datetime.now(timezone.utc) + timedelta(seconds=59))
                self.assertEqual(
                    store.list_due_mission_schedules((next_due - timedelta(seconds=1)).isoformat()),
                    [],
                )

                second = store.claim_due_mission_schedule(schedule["id"], queued["due_at"])
                self.assertEqual(second["occurrence"], 2)
                second_messages = first_messages + [{"role": "user", "content": "Check for updates again"}]
                store.deliver_mission_schedule(
                    schedule["id"], second["claim_token"], mission_id, second_messages,
                )
                store.update_mission(mission_id, second_messages, "completed")
                store.finish_mission_schedule(schedule["id"], "completed")

                finished = store.list_mission_schedules()[0]
                self.assertEqual(finished["status"], "delivered")
                self.assertEqual(finished["occurrences"], 2)
                self.assertEqual(finished["remaining_repeats"], 0)
                self.assertEqual(store.list_due_mission_schedules(), [])

                stopped_mission = store.create_mission("paused repeat", "local", {"locality": "local"}, [])
                store.update_mission(stopped_mission, [], "completed")
                stopped = store.schedule_mission_resume(
                    stopped_mission,
                    due,
                    "Check once",
                    repeat_interval_seconds=60,
                    repeat_count=2,
                )
                stopped_claim = store.claim_due_mission_schedule(
                    stopped["id"], (datetime.fromisoformat(due) + timedelta(seconds=1)).isoformat(),
                )
                store.deliver_mission_schedule(
                    stopped["id"], stopped_claim["claim_token"], stopped_mission,
                    [{"role": "user", "content": "Check once"}],
                )
                store.finish_mission_schedule(stopped["id"], "paused")
                stopped_state = {item["id"]: item for item in store.list_mission_schedules()}[stopped["id"]]
                self.assertEqual(stopped_state["status"], "delivered")
                self.assertEqual(stopped_state["remaining_repeats"], 0)

    def test_database_schema_v6_migrates_existing_schedules_as_one_shot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "jarvis.sqlite3"
            with StateStore(database) as store:
                mission_id = store.create_mission("preserve schedule", "local", {"locality": "local"}, [])
                due = (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat()
                schedule = store.schedule_mission_resume(mission_id, due, "continue later")
                store._db.execute("ALTER TABLE mission_schedules DROP COLUMN occurrences")
                store._db.execute("ALTER TABLE mission_schedules DROP COLUMN remaining_repeats")
                store._db.execute("ALTER TABLE mission_schedules DROP COLUMN repeat_interval_seconds")
                store._db.execute("PRAGMA user_version = 6")

            with StateStore(database) as store:
                self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], 11)
                migrated = store.list_mission_schedules(include_instruction=True)[0]
                self.assertEqual(migrated["id"], schedule["id"])
                self.assertEqual(migrated["instruction"], "continue later")
                self.assertIsNone(migrated["repeat_interval_seconds"])
                self.assertEqual(migrated["remaining_repeats"], 0)
                self.assertEqual(migrated["occurrences"], 0)

    def test_database_schema_v3_migrates_schedules_and_model_budget_tables(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "jarvis.sqlite3"
            with StateStore(database) as store:
                mission_id = store.create_mission("preserve this mission", "local", {"locality": "local"}, [])
                store._db.execute("DROP TABLE mission_schedules")
                store._db.execute("PRAGMA user_version = 3")
            with StateStore(database) as store:
                version = store._db.execute("PRAGMA user_version").fetchone()[0]
                exists = store._db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='mission_schedules'"
                ).fetchone()
                model_budget = store._db.execute(
                    "SELECT name FROM sqlite_master WHERE type='table' AND name='mission_model_calls'"
                ).fetchone()
                self.assertEqual(version, SCHEMA_VERSION)
                self.assertIsNotNone(exists)
                self.assertIsNotNone(model_budget)
                self.assertEqual(store.load_mission(mission_id)["goal"], "preserve this mission")

    def test_database_schema_v5_migrates_protected_worker_checkpoints_and_cascades(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "jarvis.sqlite3"
            with StateStore(database) as store:
                mission_id = store.create_mission("resume worker state", "local", {"locality": "local"}, [])
                store._db.execute("DROP TABLE agent_worker_checkpoints")
                store._db.execute("PRAGMA user_version = 5")

            with StateStore(database) as store:
                worker_key = hashlib.sha256(b"reader-worker").hexdigest()
                checkpoint = {
                    "version": 1,
                    "messages": [{"role": "tool", "content": "private file excerpt"}],
                    "pending_tool_calls": [],
                    "pending_tool_index": 0,
                }
                store.save_agent_worker_checkpoint(mission_id, worker_key, "running", checkpoint)
                self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], 11)
                self.assertEqual(
                    store.load_agent_worker_checkpoint(mission_id, worker_key),
                    {"status": "running", "checkpoint": checkpoint},
                )
                self.assertTrue(store.delete_mission(mission_id))
                remaining = store._db.execute(
                    "SELECT COUNT(*) FROM agent_worker_checkpoints WHERE mission_id=?", (mission_id,)
                ).fetchone()[0]
                self.assertEqual(remaining, 0)

    def test_newer_database_schema_is_rejected_without_overwriting_it(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "jarvis.sqlite3"
            connection = sqlite3.connect(database)
            connection.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
            connection.close()
            with self.assertRaisesRegex(StorageError, "newer than this runtime supports"):
                StateStore(database)
            connection = sqlite3.connect(database)
            version = connection.execute("PRAGMA user_version").fetchone()[0]
            connection.close()
            self.assertEqual(version, SCHEMA_VERSION + 1)

    def test_database_schema_v1_migrates_file_operation_ledger_and_cascades(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "jarvis.sqlite3"
            connection = sqlite3.connect(database)
            connection.executescript(
                """
                CREATE TABLE missions (
                    id TEXT PRIMARY KEY, goal BLOB NOT NULL, provider TEXT NOT NULL,
                    status TEXT NOT NULL, messages BLOB NOT NULL, privacy_json TEXT NOT NULL,
                    created_at TEXT NOT NULL, updated_at TEXT NOT NULL
                );
                CREATE TABLE mission_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL, kind TEXT NOT NULL, details BLOB NOT NULL
                );
                CREATE TABLE files (
                    id INTEGER PRIMARY KEY, path TEXT NOT NULL UNIQUE, root TEXT NOT NULL,
                    size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, content TEXT NOT NULL DEFAULT '',
                    generation INTEGER NOT NULL DEFAULT 0, indexed_at TEXT NOT NULL
                );
                PRAGMA user_version = 1;
                """
            )
            connection.close()

            with StateStore(database) as store:
                version = store._db.execute("PRAGMA user_version").fetchone()[0]
                self.assertEqual(version, SCHEMA_VERSION)
                mission_id = store.create_mission("ledger migration", "local", {"locality": "local"}, [])
                operation_id = store.begin_file_operation(
                    mission_id,
                    "copy",
                    {"source": "C:/granted/source.txt", "destination": "C:/granted/copy.txt"},
                )
                self.assertIsNotNone(store.get_file_operation(operation_id))
                edit_id = store.begin_file_operation(
                    mission_id,
                    "edit",
                    {"source": "C:/granted/note.txt", "destination": "C:/granted/note.txt"},
                )
                self.assertEqual(store.get_file_operation(edit_id)["action"], "edit")
                self.assertTrue(store.delete_mission(mission_id))
                self.assertIsNone(store.get_file_operation(operation_id))
                self.assertIsNone(store.get_file_operation(edit_id))

    def test_database_schema_v2_migration_preserves_existing_file_operations(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            database = Path(temp) / "jarvis.sqlite3"
            with StateStore(database) as store:
                mission_id = store.create_mission("preserve v2 ledger", "local", {"locality": "local"}, [])
                operation_id = store.begin_file_operation(
                    mission_id,
                    "copy",
                    {"source": "C:/granted/source.txt", "destination": "C:/granted/copy.txt"},
                )
            connection = sqlite3.connect(database)
            connection.execute("DROP INDEX file_operations_created_idx")
            connection.execute(
                "CREATE TABLE file_operations_v2 ("
                "id TEXT PRIMARY KEY, mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE, "
                "action TEXT NOT NULL CHECK(action IN ('copy', 'move')), payload BLOB NOT NULL, "
                "status TEXT NOT NULL CHECK(status IN ('running', 'complete', 'failed', 'undoing', 'undone')), "
                "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
            )
            connection.execute("INSERT INTO file_operations_v2 SELECT * FROM file_operations")
            connection.execute("DROP TABLE file_operations")
            connection.execute("ALTER TABLE file_operations_v2 RENAME TO file_operations")
            connection.execute("CREATE INDEX file_operations_created_idx ON file_operations(created_at DESC)")
            connection.execute("PRAGMA user_version = 2")
            connection.commit()
            connection.close()

            with StateStore(database) as store:
                self.assertEqual(store._db.execute("PRAGMA user_version").fetchone()[0], SCHEMA_VERSION)
                self.assertEqual(store.get_file_operation(operation_id)["action"], "copy")
                edit_id = store.begin_file_operation(
                    mission_id,
                    "edit",
                    {"source": "C:/granted/note.txt", "destination": "C:/granted/note.txt"},
                )
                self.assertEqual(store.get_file_operation(edit_id)["action"], "edit")

    def test_files_operations_lists_and_undo_verifies_copy_and_move(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            archive = root / "archive"
            archive.mkdir(parents=True)
            copy_source = root / "copy-source.txt"
            copy_source.write_text("copy me", encoding="utf-8")
            move_source = root / "move-source.txt"
            move_source.write_text("move me", encoding="utf-8")
            copy_destination = archive / "copy.txt"
            move_destination = archive / "moved.txt"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            self.assertFalse(registry.get("files.operations").approval_required)
            self.assertTrue(registry.get("files.undo").approval_required)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("recover file changes", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                copied = registry.execute(
                    "files.copy",
                    {"source": str(copy_source), "destination": str(copy_destination)},
                    context,
                    lambda _tool, _args: True,
                )
                moved = registry.execute(
                    "files.move",
                    {"source": str(move_source), "destination": str(move_destination)},
                    context,
                    lambda _tool, _args: True,
                )
                listing = registry.execute("files.operations", {}, context, lambda _tool, _args: False)
                self.assertEqual({item["operation_id"] for item in listing["operations"]}, {copied["operation_id"], moved["operation_id"]})
                self.assertTrue(all(item["undo_available"] for item in listing["operations"]))

                copy_undo = registry.execute(
                    "files.undo",
                    {"operation_id": copied["operation_id"], "current_path": str(copy_destination), "restore_path": ""},
                    context,
                    lambda _tool, _args: True,
                )
                self.assertFalse(copy_destination.exists())
                self.assertEqual(copy_undo["undone"], "copy")

                move_undo = registry.execute(
                    "files.undo",
                    {"operation_id": moved["operation_id"], "current_path": str(move_destination), "restore_path": str(move_source)},
                    context,
                    lambda _tool, _args: True,
                )
                self.assertFalse(move_destination.exists())
                self.assertEqual(move_source.read_text(encoding="utf-8"), "move me")
                self.assertEqual(move_undo["undone"], "move")

    def test_text_replacement_is_approved_hash_guarded_and_exactly_undoable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            path = root / "notes.md"
            original = b"\xef\xbb\xbf# Old title\r\nKeep this\r\n"
            path.write_bytes(original)
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            self.assertTrue(registry.get("files.replace_text").approval_required)
            self.assertTrue(registry.get("files.undo").approval_required)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("edit a note safely", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                read = registry.execute("files.read", {"path": str(path)}, context, lambda _tool, _args: False)
                self.assertTrue(read["editable_text"])
                self.assertEqual(read["sha256"], hashlib.sha256(original).hexdigest())
                operation_args = {
                    "path": str(path),
                    "expected_sha256": read["sha256"],
                    "content": "# New title\nKeep this\n",
                }
                denied = registry.execute("files.replace_text", operation_args, context, lambda _tool, _args: False)
                self.assertEqual(denied["status"], "denied")
                self.assertEqual(path.read_bytes(), original)

                path.write_bytes(b"# Changed outside Jarvis\r\n")
                with self.assertRaisesRegex(ValueError, "changed after it was read"):
                    registry.execute("files.replace_text", operation_args, context, lambda _tool, _args: True)
                self.assertEqual(path.read_bytes(), b"# Changed outside Jarvis\r\n")

                latest = registry.execute("files.read", {"path": str(path)}, context, lambda _tool, _args: False)
                edited = registry.execute(
                    "files.replace_text",
                    {**operation_args, "expected_sha256": latest["sha256"]},
                    context,
                    lambda _tool, _args: True,
                )
                self.assertTrue(edited["changed"])
                expected_edited = b"# New title\r\nKeep this\r\n"
                self.assertEqual(path.read_bytes(), expected_edited)
                operation = store.get_file_operation(edited["operation_id"])
                self.assertEqual(operation["status"], "complete")
                self.assertEqual(
                    zlib.decompress(base64.b64decode(operation["details"]["original_bytes_zlib_b64"])),
                    b"# Changed outside Jarvis\r\n",
                )
                undone = registry.execute(
                    "files.undo",
                    {"operation_id": edited["operation_id"], "current_path": str(path), "restore_path": ""},
                    context,
                    lambda _tool, _args: True,
                )
                self.assertEqual(undone["undone"], "edit")
                self.assertEqual(path.read_bytes(), b"# Changed outside Jarvis\r\n")

    def test_docx_artifact_creation_is_approved_never_overwrites_and_round_trips_content(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            destination = root / "quarterly-brief.docx"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            tool = registry.get("files.create_docx")
            self.assertIsNotNone(tool)
            self.assertTrue(tool.approval_required)
            markdown = (
                "# Quarterly Launch Brief\n\n"
                "## Summary\n"
                "The **local-first** release is ready for `review`. See [the source](https://example.org/brief).\n\n"
                "## Workstreams\n"
                "- Research current requirements\n"
                "- Verify the deliverable\n\n"
                "## Release gates\n"
                "1. Tests pass\n"
                "2. Reviewer accepts the brief\n\n"
                "> Publishing still needs user approval.\n\n"
                "| Gate | Status |\n"
                "| :--- | :---: |\n"
                "| tests | passed |\n"
                "| source\|review | ready |\n"
            )

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Create a Word brief", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                denied = registry.execute(
                    "files.create_docx", {"path": str(destination), "content": markdown},
                    context, lambda _tool, _args: False,
                )
                self.assertEqual(denied["status"], "denied")
                self.assertFalse(destination.exists())

                created = registry.execute(
                    "files.create_docx", {"path": str(destination), "content": markdown},
                    context, lambda _tool, _args: True,
                )
                self.assertEqual(created["created"], str(destination.resolve()))
                self.assertEqual(created["format"], "docx")
                self.assertTrue(created["verification"]["ooxml_package_structure_valid"])
                self.assertTrue(created["verification"]["text_round_trip"])
                self.assertEqual(created["sha256"], hashlib.sha256(destination.read_bytes()).hexdigest())

                extracted = extract_text(destination, 1_000_000)
                for expected in (
                    "Quarterly Launch Brief", "local-first", "review", "Research current requirements",
                    "Reviewer accepts the brief", "Publishing still needs user approval", "source", "ready",
                    "https://example.org/brief",
                ):
                    self.assertIn(expected, extracted)
                with self.assertRaisesRegex(FileExistsError, "Refusing to overwrite"):
                    registry.execute(
                        "files.create_docx", {"path": str(destination), "content": "Changed"},
                        context, lambda _tool, _args: True,
                    )
                with self.assertRaisesRegex(ValueError, r"\.docx destination"):
                    registry.execute(
                        "files.create_docx", {"path": str(root / "wrong.txt"), "content": "Text"},
                        context, lambda _tool, _args: True,
                    )
                with self.assertRaisesRegex(ValueError, "XML cannot represent"):
                    registry.execute(
                        "files.create_docx", {"path": str(root / "invalid.docx"), "content": "Bad\x01text"},
                        context, lambda _tool, _args: True,
                    )
                self.assertFalse((root / "wrong.txt").exists())
                self.assertFalse((root / "invalid.docx").exists())

                fallback = root / "plain-note.docx"
                registry.execute(
                    "files.create_docx", {"path": str(fallback), "content": "A short body without a heading."},
                    context, lambda _tool, _args: True,
                )
                self.assertIn("plain note", extract_text(fallback, 1_000_000))

    def test_text_undo_refuses_post_edit_user_changes_and_recovers_journal_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            path = root / "code.py"
            original = b"print('before')\n"
            path.write_bytes(original)
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("recover a text edit", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                read = registry.execute("files.read", {"path": str(path)}, context, lambda _tool, _args: False)
                real_update = store.update_file_operation

                def fail_finalize(operation_id: str, status: str, updates: dict | None = None) -> None:
                    if status == "complete":
                        raise OSError("simulated ledger finalize failure")
                    real_update(operation_id, status, updates)

                with patch.object(store, "update_file_operation", side_effect=fail_finalize):
                    with self.assertRaisesRegex(OSError, "ledger finalize failure"):
                        registry.execute(
                            "files.replace_text",
                            {"path": str(path), "expected_sha256": read["sha256"], "content": "print('after')\n"},
                            context,
                            lambda _tool, _args: True,
                        )
                operation = store.list_file_operations(1)[0]
                self.assertEqual(operation["status"], "failed")
                self.assertEqual(path.read_text(encoding="utf-8"), "print('after')\n")
                path.write_text("user's later change\n", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "changed after Jarvis wrote it"):
                    registry.execute(
                        "files.undo",
                        {"operation_id": operation["id"], "current_path": str(path), "restore_path": ""},
                        context,
                        lambda _tool, _args: True,
                    )
                self.assertEqual(path.read_text(encoding="utf-8"), "user's later change\n")
                with patch.object(store, "update_file_operation", wraps=real_update):
                    path.write_bytes(b"print('after')\n")
                    restored = registry.execute(
                        "files.undo",
                        {"operation_id": operation["id"], "current_path": str(path), "restore_path": ""},
                        context,
                        lambda _tool, _args: True,
                    )
                self.assertEqual(restored["undone"], "edit")
                self.assertEqual(path.read_bytes(), original)

    def test_text_replacement_rejects_binary_oversized_and_unsupported_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            binary = root / "binary.txt"
            binary.write_bytes(b"\xff\xfe\x00\x01")
            oversized = root / "large.txt"
            oversized.write_bytes(b"x" * 1_000_001)
            unsupported = root / "archive.bin"
            unsupported.write_bytes(b"text")
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("reject unsafe text edits", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with self.assertRaisesRegex(ValueError, "No text could be extracted"):
                    registry.execute("files.read", {"path": str(binary)}, context, lambda _tool, _args: False)
                with self.assertRaisesRegex(ValueError, "Binary-looking files"):
                    registry.execute(
                        "files.replace_text",
                        {"path": str(binary), "expected_sha256": hashlib.sha256(binary.read_bytes()).hexdigest(), "content": "replace"},
                        context,
                        lambda _tool, _args: True,
                    )
                read = registry.execute("files.read", {"path": str(oversized)}, context, lambda _tool, _args: False)
                self.assertFalse(read["editable_text"])
                with self.assertRaisesRegex(ValueError, "text file limit"):
                    registry.execute(
                        "files.replace_text",
                        {"path": str(oversized), "expected_sha256": read["sha256"], "content": "replace"},
                        context,
                        lambda _tool, _args: True,
                    )
                with self.assertRaisesRegex(ValueError, "supported text-file extensions"):
                    registry.execute(
                        "files.replace_text",
                        {
                            "path": str(unsupported),
                            "expected_sha256": hashlib.sha256(b"text").hexdigest(),
                            "content": "replace",
                        },
                        context,
                        lambda _tool, _args: True,
                    )
                self.assertEqual(binary.read_bytes(), b"\xff\xfe\x00\x01")
                self.assertEqual(oversized.stat().st_size, 1_000_001)
                self.assertEqual(unsupported.read_bytes(), b"text")

    def test_file_undo_refuses_modified_copy_and_move_path_collision(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            archive = root / "archive"
            archive.mkdir(parents=True)
            copy_source = root / "source.txt"
            copy_source.write_text("original", encoding="utf-8")
            copy_destination = archive / "copy.txt"
            move_source = root / "move.txt"
            move_source.write_text("moved content", encoding="utf-8")
            move_destination = archive / "move.txt"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("refuse unsafe undo", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                copied = registry.execute(
                    "files.copy", {"source": str(copy_source), "destination": str(copy_destination)}, context,
                    lambda _tool, _args: True,
                )
                copy_destination.write_text("user changes", encoding="utf-8")
                with self.assertRaisesRegex(ValueError, "changed or cannot be verified"):
                    registry.execute(
                        "files.undo",
                        {"operation_id": copied["operation_id"], "current_path": str(copy_destination), "restore_path": ""},
                        context,
                        lambda _tool, _args: True,
                    )
                self.assertEqual(copy_destination.read_text(encoding="utf-8"), "user changes")

                moved = registry.execute(
                    "files.move", {"source": str(move_source), "destination": str(move_destination)}, context,
                    lambda _tool, _args: True,
                )
                move_source.write_text("different file", encoding="utf-8")
                with self.assertRaisesRegex(FileExistsError, "different data"):
                    registry.execute(
                        "files.undo",
                        {"operation_id": moved["operation_id"], "current_path": str(move_destination), "restore_path": str(move_source)},
                        context,
                        lambda _tool, _args: True,
                    )
                self.assertEqual(copy_destination.read_text(encoding="utf-8"), "user changes")
                self.assertEqual(move_source.read_text(encoding="utf-8"), "different file")
                self.assertEqual(move_destination.read_text(encoding="utf-8"), "moved content")

    def test_cross_device_move_records_verified_copy_before_removing_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            archive = root / "archive"
            archive.mkdir(parents=True)
            source = root / "source.bin"
            source.write_bytes(b"recoverable cross-volume bytes")
            destination = archive / "source.bin"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)

            if os.name == "nt":
                real_rename = os.rename

                def simulate_cross_volume(old: Any, new: Any) -> None:
                    if Path(old).resolve() == source.resolve():
                        raise OSError(errno.EXDEV, "simulated cross-volume move")
                    real_rename(old, new)

                patch_target = patch("jarvis.tools.files.os.rename", side_effect=simulate_cross_volume)
            else:
                real_link = os.link

                def simulate_cross_volume(old: Any, new: Any, *args: Any, **kwargs: Any) -> None:
                    if Path(old).resolve() == source.resolve():
                        raise OSError(errno.EXDEV, "simulated cross-volume move")
                    real_link(old, new, *args, **kwargs)

                patch_target = patch("jarvis.tools.files.os.link", side_effect=simulate_cross_volume)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("move with interruption", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                real_update = store.update_file_operation

                def fail_complete(operation_id: str, status: str, updates: dict | None = None) -> None:
                    if status == "complete":
                        raise OSError("simulated ledger completion failure")
                    real_update(operation_id, status, updates)

                with patch.object(store, "update_file_operation", side_effect=fail_complete), patch_target:
                    with self.assertRaisesRegex(OSError, "ledger completion failure"):
                        registry.execute(
                            "files.move",
                            {"source": str(source), "destination": str(destination)},
                            context,
                            lambda _tool, _args: True,
                        )
                operations = store.list_file_operations(1)
                operation = operations[0]
                self.assertEqual(operation["status"], "failed")
                self.assertEqual(operation["details"]["sha256"], hashlib.sha256(destination.read_bytes()).hexdigest())
                self.assertFalse(source.exists())
                restored = registry.execute(
                    "files.undo",
                    {"operation_id": operation["id"], "current_path": str(destination), "restore_path": str(source)},
                    context,
                    lambda _tool, _args: True,
                )
                self.assertEqual(restored["undone"], "move")
                self.assertEqual(source.read_bytes(), b"recoverable cross-volume bytes")
                self.assertFalse(destination.exists())

    def test_index_search_respects_granted_roots_and_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            allowed = base / "allowed"
            other = base / "other"
            excluded = allowed / "node_modules"
            allowed.mkdir()
            other.mkdir()
            excluded.mkdir()
            visible = allowed / "notes.txt"
            hidden = excluded / "notes.txt"
            outside = other / "notes.txt"
            visible.write_text("saffron decision", encoding="utf-8")
            hidden.write_text("saffron dependency", encoding="utf-8")
            outside.write_text("saffron outside", encoding="utf-8")
            with StateStore(base / "data" / "jarvis.sqlite3") as store:
                generation = store.begin_index_generation()
                for path, root in ((visible, allowed), (hidden, allowed), (outside, other)):
                    store.upsert_indexed_file(path, root, path.stat().st_size, path.stat().st_mtime_ns, path.read_text(encoding="utf-8"), generation)
                results = store.search_files("saffron", roots=(allowed,), excluded_directories=("node_modules",))
                paths = {Path(item["path"]).resolve() for item in results}
                self.assertIn(visible.resolve(), paths)
                self.assertNotIn(hidden.resolve(), paths)
                self.assertNotIn(outside.resolve(), paths)

    def test_index_search_supports_filename_extension_and_timezone_bounds(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "library"
            root.mkdir()
            dated_markdown = root / "quarterly-plan.md"
            unrelated_csv = root / "quarterly-data.csv"
            old_markdown = root / "old-quarterly-plan.md"
            for path, content in (
                (dated_markdown, "unrelated body text"),
                (unrelated_csv, "quarterly plan body text"),
                (old_markdown, "historical notes"),
            ):
                path.write_text(content, encoding="utf-8")
            os.utime(dated_markdown, ns=(1_738_368_000_000_000_000, 1_738_368_000_000_000_000))
            os.utime(unrelated_csv, ns=(1_738_368_000_000_000_000, 1_738_368_000_000_000_000))
            os.utime(old_markdown, ns=(1_704_067_200_000_000_000, 1_704_067_200_000_000_000))
            settings = make_settings(base / "data", (root,))

            with StateStore(settings.database_path) as store:
                generation = store.begin_index_generation()
                for path in (dated_markdown, unrelated_csv, old_markdown):
                    store.upsert_indexed_file(
                        path, root, path.stat().st_size, path.stat().st_mtime_ns,
                        path.read_text(encoding="utf-8"), generation,
                    )
                filename_hits = store.search_files("quarterly plan", roots=(root,))
                normalize = lambda value: os.path.normcase(str(value))
                self.assertIn(normalize(dated_markdown.resolve()), {normalize(row["path"]) for row in filename_hits})
                with patch.object(store, "has_fts", False):
                    fallback_hits = store.search_files("quarterly plan", roots=(root,))
                self.assertIn(normalize(dated_markdown.resolve()), {normalize(row["path"]) for row in fallback_hits})

                mission_id = store.create_mission("file search", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                file_tools.install_file_tools(registry)
                result = registry.execute(
                    "files.search",
                    {
                        "extensions": ["md"],
                        "modified_after": "2025-01-01T00:00:00Z",
                        "modified_before": "2025-03-01T00:00:00Z",
                    },
                    context,
                    lambda _tool, _args: self.fail("Read-only file search should not ask for approval."),
                )
                self.assertEqual([normalize(row["path"]) for row in result["results"]], [normalize(dated_markdown.resolve())])
                self.assertEqual(result["extensions"], [".md"])
                with self.assertRaisesRegex(ToolError, "required format"):
                    registry.execute("files.search", {"extensions": ["%"]}, context, lambda _tool, _args: False)
                with self.assertRaisesRegex(ValueError, "must include a timezone"):
                    file_tools._search({"modified_after": "2025-01-01T00:00:00"}, context)
                with self.assertRaisesRegex(ValueError, "Provide a query"):
                    file_tools._search({}, context)

    def test_offline_granted_root_keeps_its_last_known_index(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "removable-drive"
            moved = base / "drive-temporarily-unavailable"
            root.mkdir()
            sample = root / "notes.txt"
            sample.write_text("offline drive evidence", encoding="utf-8")
            settings = make_settings(base / "data", (root,))
            with StateStore(settings.database_path) as store:
                index_roots(settings, store)
                root.rename(moved)

                outcome = index_roots(settings, store)
                results = store.search_files("offline evidence", roots=(root,))

                self.assertEqual(outcome["incomplete_roots"], 1)
                self.assertEqual(outcome["removed"], 0)
                self.assertEqual([Path(item["path"]).resolve() for item in results], [sample.resolve()])

                store.remove_index_root(root)
                self.assertEqual(store.search_files("offline evidence", roots=(root,)), [])

    def test_interrupted_index_can_restart_without_reextracting_committed_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "large-drive"
            root.mkdir()
            for index in range(1_050):
                (root / f"notes-{index:04}.txt").write_text(f"indexed item {index}", encoding="utf-8")
            settings = make_settings(base / "data", (root,))
            with StateStore(settings.database_path) as store:
                def interrupt_at_checkpoint(_root: Path, scanned: int, _changed: int) -> None:
                    if scanned >= 1_000:
                        raise KeyboardInterrupt

                with self.assertRaises(KeyboardInterrupt):
                    index_roots(settings, store, progress=interrupt_at_checkpoint)
                partial = store.file_index_status()
                self.assertGreater(partial["indexed_files"], 0)
                self.assertLess(partial["indexed_files"], 1_000)

                with patch("jarvis.tools.files.extract_text", wraps=extract_text) as extract:
                    completed = index_roots(settings, store)
                final = store.file_index_status()

            self.assertEqual(completed["incomplete_roots"], 0)
            self.assertEqual(completed["removed"], 0)
            self.assertEqual(final["indexed_files"], 1_050)
            self.assertEqual(final["searchable_files"], 1_050)
            self.assertEqual(extract.call_count, 1_050 - partial["indexed_files"])

    def test_file_index_status_reports_totals_and_per_root_searchability(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "drive"
            root.mkdir()
            searchable = root / "notes.txt"
            opaque = root / "archive.bin"
            searchable.write_text("searchable contents", encoding="utf-8")
            opaque.write_bytes(b"\\x00\\x01")
            settings = make_settings(base / "data", (root,))
            with StateStore(settings.database_path) as store:
                index_roots(settings, store)
                status = store.file_index_status()

            self.assertEqual(status["indexed_files"], 2)
            self.assertEqual(status["searchable_files"], 1)
            self.assertEqual(status["indexed_bytes"], searchable.stat().st_size + opaque.stat().st_size)
            self.assertEqual(status["roots"][0]["indexed_files"], 2)
            self.assertIsNotNone(status["last_indexed_at"])

    def test_incomplete_drive_scan_preserves_unreadable_subtree_until_complete_scan(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "drive"
            blocked = root / "restricted"
            blocked.mkdir(parents=True)
            readable_file = root / "readable.txt"
            stale_file = blocked / "old-notes.txt"
            readable_file.write_text("ordinary file", encoding="utf-8")
            stale_file.write_text("unique retained search phrase", encoding="utf-8")
            settings = make_settings(base / "data", (root,))
            with StateStore(settings.database_path) as store:
                index_roots(settings, store)
                stale_file.unlink()

                real_scandir = os.scandir

                def deny_blocked_directory(path: Any) -> Any:
                    if Path(path).resolve() == blocked.resolve():
                        raise PermissionError("simulated unreadable directory")
                    return real_scandir(path)

                with patch("jarvis.tools.files.os.scandir", side_effect=deny_blocked_directory):
                    partial = index_roots(settings, store)

                self.assertEqual(partial["incomplete_roots"], 1)
                self.assertEqual(partial["removed"], 0)
                self.assertEqual(len(store.search_files("unique retained", roots=(root,))), 1)

                complete = index_roots(settings, store)
                self.assertEqual(complete["incomplete_roots"], 0)
                self.assertEqual(complete["removed"], 1)
                self.assertEqual(store.search_files("unique retained", roots=(root,)), [])

    def test_file_reads_are_bounded_and_granted_paths_are_enforced(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            sample = root / "small.txt"
            sample.write_text("safe", encoding="utf-8")
            self.assertEqual(extract_text(sample, 4), "safe")
            sample.write_text("too large", encoding="utf-8")
            self.assertEqual(extract_text(sample, 4), "")
            self.assertEqual(resolve_granted_path(str(sample), (root,)), sample.resolve())
            with self.assertRaises(FilePolicyError):
                resolve_granted_path(str(base / "outside.txt"), (root,))
            excluded = root / "node_modules"
            excluded.mkdir()
            with self.assertRaises(FilePolicyError):
                resolve_granted_path(str(excluded / "package.txt"), (root,), excluded_directories=("node_modules",))

    def test_file_listing_is_bounded_sorted_and_respects_exclusions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            (root / "folder").mkdir(parents=True)
            (root / "node_modules").mkdir()
            (root / "zeta.txt").write_text("z", encoding="utf-8")
            (root / "alpha.txt").write_text("a", encoding="utf-8")
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            self.assertFalse(registry.get("files.list").approval_required)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("List granted folder", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                result = registry.execute(
                    "files.list",
                    {"path": str(root), "limit": 2},
                    context,
                    lambda _tool, _args: False,
                )

            self.assertEqual([entry["name"] for entry in result["entries"]], ["folder", "alpha.txt"])
            self.assertEqual(result["listed"], 2)
            self.assertTrue(result["truncated"])
            self.assertEqual(result["skipped"], 1)

    def test_copy_and_move_are_approved_verified_and_never_overwrite(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            archive = root / "archive"
            archive.mkdir(parents=True)
            source = root / "source.bin"
            payload = bytes(range(256)) * 4_097
            source.write_bytes(payload)
            destination = archive / "copy.bin"
            moved = archive / "renamed.bin"
            outside = base / "outside.bin"
            outside.write_bytes(b"keep me")
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            self.assertTrue(registry.get("files.copy").approval_required)
            self.assertTrue(registry.get("files.move").approval_required)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Archive a file", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                arguments = {"source": str(source), "destination": str(destination)}
                denied = registry.execute("files.copy", arguments, context, lambda _tool, _args: False)
                self.assertEqual(denied["status"], "denied")
                self.assertFalse(destination.exists())

                copied = registry.execute("files.copy", arguments, context, lambda _tool, _args: True)
                self.assertTrue(copied["verified"])
                self.assertEqual(copied["size_bytes"], len(payload))
                self.assertEqual(destination.read_bytes(), payload)

                destination.write_bytes(b"must remain untouched")
                with self.assertRaises(FileExistsError):
                    registry.execute("files.copy", arguments, context, lambda _tool, _args: True)
                self.assertEqual(destination.read_bytes(), b"must remain untouched")

                with self.assertRaises(FilePolicyError):
                    registry.execute(
                        "files.copy",
                        {"source": str(source), "destination": str(outside)},
                        context,
                        lambda _tool, _args: True,
                    )

                moved_result = registry.execute(
                    "files.move",
                    {"source": str(source), "destination": str(moved)},
                    context,
                    lambda _tool, _args: True,
                )

            self.assertFalse(source.exists())
            self.assertEqual(moved.read_bytes(), payload)
            self.assertEqual(moved_result["size_bytes"], len(payload))

    def test_copy_verification_failure_cleans_temporary_output_and_keeps_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            source = root / "source.txt"
            source.write_text("source remains intact", encoding="utf-8")
            destination = root / "copy.txt"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Copy a file", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with patch("jarvis.tools.files._sha256_file", side_effect=OSError("simulated verification failure")):
                    with self.assertRaisesRegex(OSError, "verification failure"):
                        registry.execute(
                            "files.copy",
                            {"source": str(source), "destination": str(destination)},
                            context,
                            lambda _tool, _args: True,
                        )

            self.assertEqual(source.read_text(encoding="utf-8"), "source remains intact")
            self.assertFalse(destination.exists())
            self.assertEqual(list(root.glob(".jarvis-*.tmp")), [])

    def test_cross_device_move_copies_verifies_then_removes_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            destination_folder = root / "archive"
            destination_folder.mkdir(parents=True)
            source = root / "large.bin"
            source.write_bytes(b"verified bytes" * 200_000)
            destination = destination_folder / "large.bin"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)

            if os.name == "nt":
                real_rename = os.rename

                def simulate_cross_volume(old: Any, new: Any) -> None:
                    if Path(old).resolve() == source.resolve():
                        raise OSError(errno.EXDEV, "simulated cross-volume move")
                    real_rename(old, new)

                patch_target = patch("jarvis.tools.files.os.rename", side_effect=simulate_cross_volume)
            else:
                real_link = os.link

                def simulate_cross_volume(old: Any, new: Any, *args: Any, **kwargs: Any) -> None:
                    if Path(old).resolve() == source.resolve():
                        raise OSError(errno.EXDEV, "simulated cross-volume move")
                    real_link(old, new, *args, **kwargs)

                patch_target = patch("jarvis.tools.files.os.link", side_effect=simulate_cross_volume)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Move file across volumes", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with patch_target:
                    result = registry.execute(
                        "files.move",
                        {"source": str(source), "destination": str(destination)},
                        context,
                        lambda _tool, _args: True,
                    )

            self.assertEqual(result["method"], "verified-copy-delete")
            self.assertTrue(result["size_bytes"] > 0)
            self.assertFalse(source.exists())
            self.assertEqual(destination.read_bytes(), b"verified bytes" * 200_000)

    def test_cross_device_move_preserves_source_if_it_changes_after_copy(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            destination_folder = root / "archive"
            destination_folder.mkdir(parents=True)
            source = root / "changing.bin"
            source.write_bytes(b"original")
            destination = destination_folder / "changing.bin"
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            from jarvis.tools import files as file_tools

            real_copy = file_tools._copy_file_atomic

            def copy_then_modify(source_path: Path, destination_path: Path) -> dict[str, object]:
                result = real_copy(source_path, destination_path)
                source_path.write_bytes(b"changed after copy")
                return result

            if os.name == "nt":
                real_rename = os.rename

                def fail_source_rename(old: Any, new: Any) -> None:
                    if Path(old).resolve() == source.resolve():
                        raise OSError(errno.EXDEV, "simulated cross-volume move")
                    real_rename(old, new)

                patch_target = patch(
                    "jarvis.tools.files.os.rename",
                    side_effect=fail_source_rename,
                )
            else:
                real_link = os.link

                def fail_source_link(old: Any, new: Any, *args: Any, **kwargs: Any) -> None:
                    if Path(old).resolve() == source.resolve():
                        raise OSError(errno.EXDEV, "simulated cross-volume move")
                    real_link(old, new, *args, **kwargs)

                patch_target = patch("jarvis.tools.files.os.link", side_effect=fail_source_link)

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("Move changing file", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with patch("jarvis.tools.files._copy_file_atomic", side_effect=copy_then_modify), patch_target:
                    with self.assertRaisesRegex(OSError, "Source file changed"):
                        registry.execute(
                            "files.move",
                            {"source": str(source), "destination": str(destination)},
                            context,
                            lambda _tool, _args: True,
                        )

            self.assertTrue(source.exists())
            self.assertEqual(source.read_bytes(), b"changed after copy")
            self.assertFalse(destination.exists())

    def test_office_extraction_rejects_a_large_expanded_archive_member(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            document = Path(temp) / "large.docx"
            payload = b"<root>" + b"x" * 17_000_000 + b"</root>"
            with zipfile.ZipFile(document, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("word/document.xml", payload)
            self.assertLess(document.stat().st_size, 2_000_000)
            with self.assertRaisesRegex(ValueError, "expands beyond the indexing limit"):
                extract_text(document, 2_000_000)

    def test_office_file_read_hashes_the_exact_bytes_used_for_extraction(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            document = root / "brief.docx"
            with zipfile.ZipFile(document, "w", compression=zipfile.ZIP_DEFLATED) as archive:
                archive.writestr("word/document.xml", "<document><p>Confidential launch plan</p></document>")
            original = document.read_bytes()
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("read office source", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                read_original = file_tools.extract_text_bytes

                def read_then_change(path: Path, payload: bytes, maximum: int) -> str:
                    extracted = read_original(path, payload, maximum)
                    path.write_bytes(b"changed after exact-byte extraction")
                    return extracted

                with patch("jarvis.tools.files.extract_text_bytes", side_effect=read_then_change):
                    result = registry.execute("files.read", {"path": str(document)}, context, lambda *_: False)

            self.assertIn("Confidential launch plan", result["content"])
            self.assertEqual(result["sha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(result["size_bytes"], len(original))
            self.assertNotEqual(document.read_bytes(), original)

    def test_pdf_file_read_hashes_the_exact_bytes_given_to_the_parser(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "granted"
            root.mkdir()
            document = root / "brief.pdf"
            original = b"%PDF test snapshot bytes"
            document.write_bytes(original)
            parser_inputs: list[bytes] = []

            class FakePdfReader:
                def __init__(self, stream: Any, *, strict: bool):
                    self.payload = stream.read()
                    parser_inputs.append(self.payload)
                    self.pages = [SimpleNamespace(extract_text=lambda: "Verified PDF source text")]
                    document.write_bytes(b"changed after parser snapshot")

            fake_pypdf = ModuleType("pypdf")
            fake_pypdf.PdfReader = FakePdfReader
            settings = make_settings(base / "data", (root,))
            registry = ToolRegistry()
            install_file_tools(registry)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("read PDF source", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                with patch.dict(sys.modules, {"pypdf": fake_pypdf}):
                    result = registry.execute("files.read", {"path": str(document)}, context, lambda *_: False)

            self.assertIn("Verified PDF source text", result["content"])
            self.assertEqual(result["sha256"], hashlib.sha256(original).hexdigest())
            self.assertEqual(result["size_bytes"], len(original))
            self.assertEqual(parser_inputs, [original])
            self.assertNotEqual(document.read_bytes(), original)


class MissionRecoveryAndResourceTests(unittest.TestCase):
    def test_resumed_mission_stops_before_provider_when_shared_budget_is_exhausted(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(
                base / "data",
                (),
                max_mission_model_tokens=4_096,
                max_model_output_tokens=1_024,
            )
            provider_settings = ProviderSettings(
                "fake", "local", "http://127.0.0.1", "fake-model", "", 5,
                context_window_tokens=4_096,
            )
            provider = QueueProvider(ModelResponse(text="must not be called"))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission(
                    "continue after spending", "local", {"locality": "local"},
                    [{"role": "system", "content": "old system"}, {"role": "user", "content": "saved goal"}],
                )
                store.update_mission(mission_id, store.load_mission(mission_id)["messages"], "paused")
                store.reserve_mission_model_call(mission_id, "lead", 3_072, 1_024, 4_096, 96)
                runner = MissionRunner(
                    settings,
                    store,
                    "local",
                    provider_settings,
                    lambda _tool, _args: False,
                    ToolRegistry(),
                    provider,
                )

                result = runner.resume(mission_id, "continue")
                mission = store.load_mission(mission_id)

            self.assertEqual(result.status, "paused")
            self.assertIn("no provider request was sent", result.text)
            self.assertEqual(provider.requests, [])
            self.assertEqual(mission["status"], "paused")

    def test_runner_blocks_overlapping_resume_before_changing_mission_state(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = QueueProvider(ModelResponse(text="the duplicate run must not execute"))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission(
                    "resume exactly once", "local", {"locality": "local"},
                    [{"role": "user", "content": "original transcript"}],
                )
                store.update_mission(mission_id, store.load_mission(mission_id)["messages"], "paused")
                before = store.load_mission(mission_id)
                runner = MissionRunner(
                    settings, store, "local", provider_settings, lambda _tool, _args: False,
                    ToolRegistry(), provider,
                )

                with store.acquire_mission_run_lock(mission_id):
                    with self.assertRaisesRegex(StorageError, "active Jarvis run"):
                        runner.resume(mission_id, "duplicate continuation")
                    with self.assertRaisesRegex(StorageError, "active Jarvis run"):
                        store.delete_mission(mission_id)

                after = store.load_mission(mission_id)
                self.assertEqual(after["messages"], before["messages"])
                self.assertEqual(after["status"], "paused")
                self.assertEqual(provider.requests, [])

    def test_image_data_is_not_counted_as_text_tokens_and_old_images_compact(self) -> None:
        small = [{"role": "user", "content": "look", "images": [{"mime_type": "image/jpeg", "data": "AAAA", "width": 320, "height": 240}]}]
        large = [{"role": "user", "content": "look", "images": [{"mime_type": "image/jpeg", "data": "A" * 400_000, "width": 320, "height": 240}]}]
        self.assertEqual(estimate_input_tokens(small, []), estimate_input_tokens(large, []))

        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "initial goal"},
            {"role": "user", "content": "earlier screenshot", "images": [{"mime_type": "image/jpeg", "data": "A" * 400_000, "width": 320, "height": 240}]},
            {"role": "assistant", "content": "old output " + ("x" * 9_000)},
            {"role": "user", "content": "latest instruction"},
        ]
        prepared = ContextWindowManager(4_096).prepare(messages, [])
        self.assertEqual(prepared.omitted_images, 1)
        self.assertTrue(any("1 earlier image attachment" in str(item.get("content")) for item in prepared.messages))
        self.assertFalse(any("A" * 1_000 in json.dumps(item) for item in prepared.messages))

    def test_mission_keeps_screenshot_data_out_of_tool_result_json(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            registry = ToolRegistry()
            attachment = {"mime_type": "image/jpeg", "data": "aGVsbG8=", "width": 320, "height": 240}
            registry.add(Tool(
                name="test.capture", description="Capture a test image",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="desktop_state",
                execute=lambda _args, _context: {"captured": True, "_jarvis_image_attachment": attachment},
            ))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = QueueProvider(
                ModelResponse(tool_calls=[ToolCall("capture-1", "test.capture", {})]),
                ModelResponse(text="I can see the page."),
            )
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda _tool, _args: True, registry, provider)
                result = runner.start("Inspect the browser visually")
                saved = store.load_mission(result.mission_id)["messages"]

            self.assertEqual(result.status, "completed", result.text)
            tool_result = next(message for message in saved if message.get("role") == "tool")
            image_message = next(message for message in saved if message.get("images"))
            self.assertNotIn(attachment["data"], tool_result["content"])
            self.assertEqual(image_message["images"][0], attachment)
            self.assertEqual(provider.requests[1].messages[-1]["images"][0]["data"], attachment["data"])

    def test_desktop_scroll_uses_bounded_window_relative_coordinates(self) -> None:
        class FakeRect:
            left, top = 100, 50

            def width(self) -> int:
                return 600

            def height(self) -> int:
                return 400

        class FakeWindow:
            def __init__(self) -> None:
                self.focused = False

            def rectangle(self) -> FakeRect:
                return FakeRect()

            def set_focus(self) -> None:
                self.focused = True

            def window_text(self) -> str:
                return "Editor"

        fake_window = FakeWindow()
        mouse_module = ModuleType("pywinauto.mouse")
        mouse_module.scroll = Mock()
        package_module = ModuleType("pywinauto")
        package_module.mouse = mouse_module
        with patch("jarvis.tools.desktop._find_window", return_value=fake_window), patch.dict(
            sys.modules, {"pywinauto": package_module, "pywinauto.mouse": mouse_module}
        ):
            result = desktop_tools._scroll({
                "title": "Editor", "direction": "down", "amount": 4, "x": 10, "y": 20,
            }, None)

        mouse_module.scroll.assert_called_once_with(coords=(110, 70), wheel_dist=-4)
        self.assertTrue(fake_window.focused)
        self.assertEqual(result["scrolled"], "down")

    def test_desktop_drag_stays_inside_selected_window(self) -> None:
        class FakeRect:
            left, top = 100, 50

            def width(self) -> int:
                return 600

            def height(self) -> int:
                return 400

        class FakeWindow:
            def __init__(self) -> None:
                self.drag_mouse_input = Mock()

            def rectangle(self) -> FakeRect:
                return FakeRect()

            def set_focus(self) -> None:
                return None

            def window_text(self) -> str:
                return "Editor"

        fake_window = FakeWindow()
        with patch("jarvis.tools.desktop._find_window", return_value=fake_window):
            result = desktop_tools._drag({
                "title": "Editor", "start_x": 5, "start_y": 6, "end_x": 599, "end_y": 399,
            }, None)
            with self.assertRaisesRegex(ValueError, "within the window bounds"):
                desktop_tools._drag({
                    "title": "Editor", "start_x": 600, "start_y": 6, "end_x": 20, "end_y": 30,
                }, None)

        fake_window.drag_mouse_input.assert_called_once_with(
            dst=(699, 449), src=(105, 56), button="left", absolute=True,
        )
        self.assertEqual(result["dragged_from"], {"x": 5, "y": 6})

    def test_context_manager_compacts_old_turns_without_mutating_saved_history(self) -> None:
        messages = [
            {"role": "system", "content": "system prompt"},
            {"role": "user", "content": "initial mission goal"},
            {"role": "user", "content": "keep this earlier user follow-up verbatim"},
            {"role": "assistant", "content": "old tool output " + ("x" * 9_000)},
            {"role": "user", "content": "latest instruction"},
            {"role": "assistant", "content": None, "tool_calls": [{
                "id": "latest-call", "type": "function",
                "function": {"name": "files.search", "arguments": "{\"query\":\"notes\"}"},
            }]},
            {"role": "tool", "tool_call_id": "latest-call", "name": "files.search", "content": "found one result"},
        ]
        original = json.dumps(messages, ensure_ascii=False)
        prepared = ContextWindowManager(4_096).prepare(messages, [])

        self.assertEqual(prepared.omitted_turns, 1)
        self.assertLessEqual(prepared.estimated_input_tokens, 3_072)
        self.assertEqual(json.dumps(messages, ensure_ascii=False), original)
        self.assertIn("initial mission goal", [message.get("content") for message in prepared.messages])
        self.assertTrue(any("keep this earlier user follow-up verbatim" in str(message.get("content")) for message in prepared.messages))
        self.assertTrue(any(message.get("role") == "user" and message.get("content") == "latest instruction" for message in prepared.messages))
        call_ids = {
            call["id"]
            for message in prepared.messages
            for call in (message.get("tool_calls", []) or [])
        }
        result_ids = {message.get("tool_call_id") for message in prepared.messages if message.get("role") == "tool"}
        self.assertEqual(call_ids, result_ids)

    def test_context_manager_pauses_instead_of_truncating_protected_user_content(self) -> None:
        messages = [
            {"role": "system", "content": "system"},
            {"role": "user", "content": "critical " + ("x" * 8_000)},
        ]
        with self.assertRaises(ContextBudgetError):
            ContextWindowManager(4_096).prepare(messages, [])

    def test_mission_sends_compacted_context_but_keeps_full_local_transcript(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings(
                "fake", "local", "http://127.0.0.1", "fake-model", "", 5,
                context_window_tokens=4_096,
            )
            messages = [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "initial goal"},
                {"role": "user", "content": "older follow-up"},
                {"role": "assistant", "content": "old output " + ("x" * 9_000)},
                {"role": "user", "content": "continue with latest instruction"},
            ]
            provider = QueueProvider(ModelResponse(text="done"))
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("initial goal", "test", {"locality": "local"}, messages)
                runner = MissionRunner(settings, store, "test", provider_settings, lambda _tool, _args: False, ToolRegistry(), provider)
                result = runner.resume(mission_id)
                saved = store.load_mission(mission_id)["messages"]

            self.assertEqual(result.status, "completed")
            self.assertNotIn("mission.set_plan", provider.requests[0].messages[0]["content"])
            self.assertNotIn("mission.schedule_resume", provider.requests[0].messages[0]["content"])
            self.assertEqual(saved[0]["content"], provider.requests[0].messages[0]["content"])
            self.assertTrue(any("older follow-up" in str(item.get("content")) for item in provider.requests[0].messages))
            self.assertFalse(any("x" * 1_000 in str(item.get("content")) for item in provider.requests[0].messages))
            self.assertIn("x" * 1_000, saved[3]["content"])

    def test_system_prompt_only_includes_guidance_for_enabled_tools(self) -> None:
        minimal = build_system_prompt({"test.echo"}, "local, no web or shared files")
        scoped = build_system_prompt(
            {"mission.set_plan", "mission.update_step", "desktop.wait_for_control", "files.read"},
            "local, granted files and desktop",
        )

        self.assertNotIn("research", minimal)
        self.assertNotIn("memory", minimal)
        self.assertNotIn("workers", minimal)
        self.assertIn("Short, direct tasks need no plan", scoped)
        self.assertIn("desktop.wait_for_control", scoped)
        self.assertIn("files.read", scoped)
        self.assertNotIn("research", scoped)
        self.assertNotIn("memory", scoped)

    def test_tool_failure_gets_a_bounded_recovery_attempt(self) -> None:
        class RecoveryProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                if len(self.requests) == 1:
                    return ModelResponse(tool_calls=[ToolCall("first", "test.recover", {})])
                if len(self.requests) == 2:
                    return ModelResponse(text="The first attempt did not work.")
                if len(self.requests) == 3:
                    return ModelResponse(tool_calls=[ToolCall("retry", "test.recover", {})])
                return ModelResponse(text="The result was verified.")

        attempts = 0

        def recover(_args: dict[str, Any], _context: ToolContext) -> dict[str, bool]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("temporary read failure")
            return {"verified": True}

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = RecoveryProvider()
            registry = ToolRegistry()
            registry.add(Tool(
                name="test.recover",
                description="Read-only operation that can recover from a transient error",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="public",
                execute=recover,
            ))
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: False, registry, provider)
                result = runner.start("Read and verify the requested value")
                mission = store.load_mission(result.mission_id)
                events = store.list_mission_events(result.mission_id, 50)

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.tool_calls, 2)
        self.assertEqual(attempts, 2)
        self.assertIn("Treat the error as a recoverable condition", provider.requests[1].messages[0]["content"])
        self.assertTrue(any(event["kind"] == "mission_recovery_attempted" for event in events))
        self.assertEqual(mission["status"], "completed")

    def test_tool_failure_survives_multiple_unproductive_model_turns(self) -> None:
        class RecoveryProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                turn = len(self.requests)
                if turn == 1:
                    return ModelResponse(tool_calls=[ToolCall("first", "test.recover", {})])
                if turn == 2:
                    return ModelResponse(text="")
                if turn in {3, 4, 5, 6}:
                    return ModelResponse(text="That attempt failed; I am still looking for a safe way through.")
                if turn == 7:
                    return ModelResponse(tool_calls=[ToolCall("retry", "test.recover", {})])
                return ModelResponse(text="The requested value was read and verified.")

        attempts = 0

        def recover(_args: dict[str, Any], _context: ToolContext) -> dict[str, bool]:
            nonlocal attempts
            attempts += 1
            if attempts == 1:
                raise OSError("transient read failure")
            return {"verified": True}

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = RecoveryProvider()
            registry = ToolRegistry()
            registry.add(Tool(
                name="test.recover",
                description="Read-only operation that can recover from a transient error",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="public",
                execute=recover,
            ))
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: False, registry, provider)
                result = runner.start("Read and verify the requested value")
                events = store.list_mission_events(result.mission_id, 50)

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.model_rounds, 8)
        self.assertEqual(attempts, 2)
        self.assertEqual(result.tool_calls, 2)
        recovery_events = [event for event in events if event["kind"] == "mission_recovery_attempted"]
        self.assertEqual(len(recovery_events), 5)
        self.assertTrue(any(event["details"].get("empty_response") is True for event in recovery_events))
        self.assertIn("Recovery turn 5 of 8", provider.requests[6].messages[0]["content"])

    def test_empty_model_response_gets_a_continuation_attempt(self) -> None:
        provider = QueueProvider(ModelResponse(text=""), ModelResponse(text="The requested operation is complete."))
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: False, ToolRegistry(), provider)
                result = runner.start("Complete the requested operation")
                events = store.list_mission_events(result.mission_id, 50)

        self.assertEqual(result.status, "completed")
        self.assertEqual(result.model_rounds, 2)
        self.assertTrue(any(
            event["kind"] == "mission_recovery_attempted"
            and event["details"].get("reason") == "empty_model_response"
            for event in events
        ))
        self.assertIn("Never treat an empty response as completion", provider.requests[1].messages[0]["content"])

    def test_repeated_empty_model_responses_pause_as_incomplete(self) -> None:
        provider = QueueProvider(ModelResponse(text=""), ModelResponse(text=""), ModelResponse(text=""))
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: False, ToolRegistry(), provider)
                result = runner.start("Complete the requested operation")
                mission = store.load_mission(result.mission_id)
                events = store.list_mission_events(result.mission_id, 50)

        self.assertEqual(result.status, "paused")
        self.assertEqual(result.model_rounds, 3)
        self.assertEqual(mission["status"], "paused")
        self.assertIn("without claiming completion", result.text)
        self.assertTrue(any(
            event["kind"] == "mission_paused" and event["details"].get("reason") == "empty_model_response"
            for event in events
        ))

    def test_declined_approval_stops_the_batch_without_retrying_or_running_later_calls(self) -> None:
        class DenialProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                return ModelResponse(tool_calls=[
                    ToolCall("denied-action", "test.approved_action", {}),
                    ToolCall("after-denial", "test.read", {}),
                ])

        later_calls = 0
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = DenialProvider()
            registry = ToolRegistry()
            registry.add(Tool(
                name="test.approved_action",
                description="A state-changing action that requires user approval",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="desktop_action",
                execute=lambda _args, _context: {"changed": True},
                approval_required=True,
            ))

            def read(_args: dict[str, Any], _context: ToolContext) -> dict[str, bool]:
                nonlocal later_calls
                later_calls += 1
                return {"read": True}

            registry.add(Tool(
                name="test.read",
                description="A harmless later call in the same batch",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="public",
                execute=read,
            ))
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: False, registry, provider)
                result = runner.start("Complete the requested operation")
                mission = store.load_mission(result.mission_id)
                events = store.list_mission_events(result.mission_id, 50)

        tool_messages = [message for message in mission["messages"] if message.get("role") == "tool"]
        self.assertEqual(result.status, "paused")
        self.assertEqual(mission["status"], "paused")
        self.assertIn("approval", result.text)
        self.assertEqual(len(provider.requests), 1)
        self.assertEqual(result.tool_calls, 1)
        self.assertEqual(later_calls, 0)
        self.assertEqual(len(tool_messages), 2)
        skipped = json.loads(tool_messages[1]["content"])
        self.assertEqual(skipped["status"], "skipped")
        self.assertTrue(any(
            event["kind"] == "mission_paused" and event["details"].get("reason") == "approval_declined"
            for event in events
        ))

    def test_unrecovered_tool_failure_pauses_instead_of_completing(self) -> None:
        class StoppingProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                if len(self.requests) == 1:
                    return ModelResponse(tool_calls=[ToolCall("failed", "test.fail", {})])
                return ModelResponse(text="I cannot continue.")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = StoppingProvider()
            registry = ToolRegistry()

            def fail(_args: dict[str, Any], _context: ToolContext) -> None:
                raise OSError("offline")

            registry.add(Tool(
                name="test.fail",
                description="A test tool that always fails",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="public",
                execute=fail,
            ))
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: False, registry, provider)
                result = runner.start("Complete the requested operation")
                mission = store.load_mission(result.mission_id)
                events = store.list_mission_events(result.mission_id, 50)

        self.assertEqual(result.status, "paused")
        self.assertIn("could not verify the outcome", result.text)
        self.assertEqual(len(provider.requests), MAX_TOOL_FAILURE_NO_ACTION_TURNS + 1)
        self.assertEqual(mission["status"], "paused")
        pause = next(
            event for event in events
            if event["kind"] == "mission_paused" and event["details"].get("reason") == "tool_recovery_exhausted"
        )
        self.assertEqual(pause["details"]["attempts"], MAX_TOOL_FAILURE_NO_ACTION_TURNS)

    def test_structured_tool_failures_trigger_recovery_without_success_evidence(self) -> None:
        class RecoveryProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                if len(self.requests) == 1:
                    return ModelResponse(tool_calls=[ToolCall("exit-seven", "test.command", {})])
                if len(self.requests) == 2:
                    return ModelResponse(text="The command did not work.")
                if len(self.requests) == 3:
                    return ModelResponse(tool_calls=[ToolCall("exit-zero", "test.command", {})])
                return ModelResponse(text="The command completed successfully.")

        outcomes = iter((
            {"success": False, "failure_kind": "nonzero_exit", "return_code": 7, "timed_out": False},
            {"success": True, "failure_kind": None, "return_code": 0, "timed_out": False},
        ))

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = RecoveryProvider()
            registry = ToolRegistry()
            registry.add(Tool(
                name="test.command",
                description="Run an approved command",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="local_execution",
                execute=lambda _args, _context: next(outcomes),
                approval_required=True,
            ))
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "test", provider_settings, lambda *_: True, registry, provider)
                result = runner.start("Run the command and verify its outcome")
                events = store.list_mission_events(result.mission_id, 50)

        self.assertEqual(result.status, "completed")
        self.assertIn("Treat the error as a recoverable condition", provider.requests[1].messages[0]["content"])
        failed = [event for event in events if event["kind"] == "tool_failure_detected"]
        self.assertEqual(len(failed), 1)
        self.assertEqual(failed[0]["details"]["failure_kind"], "nonzero_exit")
        saved_results = [event for event in events if event["kind"] == "tool_result_saved"]
        self.assertEqual(len(saved_results), 1)
        self.assertEqual(saved_results[0]["details"]["call_id"], "exit-zero")

    def test_tool_failure_classifier_covers_structured_outcomes_but_not_denials(self) -> None:
        self.assertEqual(_tool_failure_kind({"return_code": 3, "timed_out": False}), "nonzero_exit")
        self.assertEqual(_tool_failure_kind({"timed_out": True, "return_code": -9}), "timeout")
        self.assertEqual(_tool_failure_kind({"verified": False}), "verification_failed")
        self.assertEqual(_tool_failure_kind({"status": "unavailable"}), "unavailable")
        self.assertIsNone(_tool_failure_kind({"status": "denied"}))
        self.assertIsNone(_tool_failure_kind({"status": ["unexpected", "shape"]}))

    def test_scheduled_resume_delivers_its_instruction_once_with_mission_checkpoint(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = QueueProvider(ModelResponse(text="The scheduled check is complete."))
            with StateStore(settings.database_path) as store:
                messages = [
                    {"role": "system", "content": "legacy prompt"},
                    {"role": "user", "content": "wait for a report"},
                ]
                mission_id = store.create_mission("wait for a report", "local", {"locality": "local"}, messages)
                store.update_mission(mission_id, messages, "paused")
                due = datetime.now(timezone.utc) + timedelta(hours=1)
                schedule = store.schedule_mission_resume(mission_id, due.isoformat(), "Check for the report")
                claim_now = (datetime.fromisoformat(schedule["due_at"]) + timedelta(seconds=1)).isoformat()
                claim = store.claim_due_mission_schedule(schedule["id"], claim_now)
                runner = MissionRunner(
                    settings, store, "local", provider_settings, lambda _tool, _args: False,
                    ToolRegistry(), provider,
                )
                result = runner.resume(
                    mission_id, claim["instruction"], schedule_id=schedule["id"],
                    schedule_claim_token=claim["claim_token"],
                )
                store.finish_mission_schedule(schedule["id"], result.status)
                saved = store.load_mission(mission_id)
                events = store.list_mission_events(mission_id, 20)

            self.assertEqual(result.status, "completed")
            self.assertEqual(sum(message.get("content") == "Check for the report" for message in saved["messages"]), 1)
            self.assertEqual(saved["messages"][0]["role"], "system")
            self.assertTrue(any(event["kind"] == "mission_schedule_delivered" for event in events))
            self.assertEqual(provider.requests[0].messages[0]["content"], saved["messages"][0]["content"])

    def test_agent_uses_saved_tool_receipt_to_complete_a_mission_step(self) -> None:
        class EvidenceProvider:
            def __init__(self) -> None:
                self.requests: list[ModelRequest] = []

            def complete(self, request: ModelRequest) -> ModelResponse:
                self.requests.append(request)
                turn = len(self.requests)
                if turn == 1:
                    return ModelResponse(tool_calls=[ToolCall("plan-call", "mission.set_plan", {
                        "expected_revision": 0,
                        "steps": [{"id": "verify", "title": "Verify result", "success_condition": "The tool reports verified true"}],
                    })])
                if turn == 2:
                    return ModelResponse(tool_calls=[ToolCall("active-call", "mission.update_step", {
                        "expected_revision": 1, "step_id": "verify", "status": "active",
                    })])
                if turn == 3:
                    return ModelResponse(tool_calls=[ToolCall("verify-call", "test.verify", {})])
                if turn == 4:
                    receipt = next(
                        message["content"] for message in reversed(request.messages)
                        if message.get("role") == "tool" and message.get("name") == "test.verify"
                    )
                    marker = "Jarvis evidence event ID: "
                    evidence_id = int(receipt.split(marker, 1)[1].split(".", 1)[0])
                    return ModelResponse(tool_calls=[ToolCall("succeed-call", "mission.update_step", {
                        "expected_revision": 1,
                        "step_id": "verify",
                        "status": "succeeded",
                        "note": "The verification tool returned true.",
                        "evidence_event_ids": [evidence_id],
                    })])
                return ModelResponse(text="The result is verified.")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            provider = EvidenceProvider()
            registry = ToolRegistry()
            install_mission_tools(registry)
            registry.add(Tool(
                name="test.verify", description="Verify a result", sensitivity="public",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                execute=lambda _args, _context: {"verified": True},
            ))
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(settings, store, "local", provider_settings, lambda *_: False, registry, provider)
                result = runner.start("Verify the result and keep evidence")
                mission = store.load_mission(result.mission_id)
                events = store.list_mission_events(result.mission_id, 50)

            self.assertEqual(result.status, "completed")
            self.assertEqual(mission["plan"]["steps"][0]["status"], "succeeded")
            evidence_id = mission["plan"]["steps"][0]["evidence_event_ids"][0]
            evidence = next(event for event in events if event["id"] == evidence_id)
            self.assertEqual(evidence["kind"], "tool_result_saved")
            self.assertEqual(evidence["details"]["tool"], "test.verify")
            self.assertIn("Jarvis evidence event ID: " + str(evidence_id), str(provider.requests[3].messages))

    def test_ctrl_c_at_approval_prompt_propagates_as_pause_signal(self) -> None:
        tool = Tool(
            name="test.change",
            description="A potentially external action",
            parameters={"type": "object", "properties": {}, "additionalProperties": False},
            sensitivity="public",
            execute=lambda _args, _context: None,
            approval_required=True,
        )
        with patch("sys.stdin.isatty", return_value=True), patch("builtins.input", side_effect=KeyboardInterrupt):
            with redirect_stdout(StringIO()), self.assertRaises(KeyboardInterrupt):
                _approval_prompt(tool, {})

    def test_interrupted_action_is_recorded_and_not_replayed_on_resume(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            calls: list[str] = []
            registry = ToolRegistry()
            registry.add(Tool(
                name="test.change",
                description="A potentially external action",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="public",
                execute=lambda _args, _context: calls.append("executed"),
            ))
            provider = QueueProvider(ModelResponse(text="Resumed without repeating the action."))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            messages = [
                {"role": "system", "content": "system"},
                {"role": "user", "content": "do it once"},
                {"role": "assistant", "content": None, "tool_calls": [{
                    "id": "pending-call", "type": "function",
                    "function": {"name": "test.change", "arguments": "{}"},
                }]},
            ]
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission(
                    "do it once", "test", {"locality": "local"}, messages,
                )
                runner = MissionRunner(settings, store, "test", provider_settings, lambda _tool, _args: True, registry, provider)
                result = runner.resume(mission_id)
                self.assertEqual(result.status, "completed")
                self.assertEqual(calls, [])
                request_messages = provider.requests[0].messages
                interrupted = [item for item in request_messages if item.get("role") == "tool"]
                self.assertEqual(len(interrupted), 1)
                self.assertIn('"status":"interrupted"', interrupted[0]["content"])

    def test_keyboard_interrupt_saves_paused_mission_state(self) -> None:
        class InterruptingProvider:
            def complete(self, _request: ModelRequest) -> ModelResponse:
                raise KeyboardInterrupt

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            with StateStore(settings.database_path) as store:
                runner = MissionRunner(
                    settings, store, "test", provider_settings, lambda _tool, _args: False,
                    ToolRegistry(), InterruptingProvider(),
                )
                result = runner.start("pause this mission")
                self.assertEqual(result.status, "paused")
                self.assertEqual(store.load_mission(result.mission_id)["status"], "paused")
                reasons = [row[0] for row in store._db.execute(
                    "SELECT kind FROM mission_events WHERE mission_id=?", (result.mission_id,)
                )]
                self.assertIn("mission_paused", reasons)

    def test_keyboard_interrupt_does_not_replay_uncertain_tool_call(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = make_settings(base / "data", (base,))
            calls: list[str] = []

            def interrupt_after_side_effect(_args: dict[str, Any], _context: ToolContext) -> None:
                calls.append("attempted")
                raise KeyboardInterrupt

            registry = ToolRegistry()
            registry.add(Tool(
                name="test.change",
                description="A potentially external action",
                parameters={"type": "object", "properties": {}, "additionalProperties": False},
                sensitivity="public",
                execute=interrupt_after_side_effect,
            ))
            provider_settings = ProviderSettings("fake", "local", "http://127.0.0.1", "fake-model", "", 5)
            first_provider = QueueProvider(ModelResponse(tool_calls=[ToolCall("once", "test.change", {})]))
            with StateStore(settings.database_path) as store:
                first_runner = MissionRunner(
                    settings, store, "test", provider_settings, lambda _tool, _args: True, registry, first_provider,
                )
                paused = first_runner.start("change something once")
                self.assertEqual(paused.status, "paused")
                self.assertEqual(store.load_mission(paused.mission_id)["status"], "paused")

                recovery_provider = QueueProvider(ModelResponse(text="Checked the uncertain action."))
                recovery_runner = MissionRunner(
                    settings, store, "test", provider_settings, lambda _tool, _args: True, registry, recovery_provider,
                )
                resumed = recovery_runner.resume(paused.mission_id)
                self.assertEqual(resumed.status, "completed")
                self.assertEqual(calls, ["attempted"])
                tool_results = [message for message in recovery_provider.requests[0].messages if message.get("role") == "tool"]
                self.assertEqual(len(tool_results), 1)
                self.assertIn('"status":"interrupted"', tool_results[0]["content"])

    def test_local_command_output_is_capped_while_streaming(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = make_settings(root / "data", (root,))
            context = SimpleNamespace(settings=settings)
            result = _run_command({
                "executable": sys.executable,
                "arguments": ["-c", "print('x' * 40000)"],
                "cwd": str(root),
                "timeout_seconds": 10,
            }, context)
            self.assertTrue(result["success"])
            self.assertIsNone(result["failure_kind"])
            self.assertEqual(result["return_code"], 0)
            self.assertFalse(result["timed_out"])
            self.assertIn("[OUTPUT TRUNCATED BY JARVIS]", result["output"])
            self.assertLessEqual(len(result["output"].encode("utf-8")), MAX_COMMAND_OUTPUT_BYTES + 64)

    def test_local_command_timeout_is_reported(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = make_settings(root / "data", (root,))
            context = SimpleNamespace(settings=settings)
            result = _run_command({
                "executable": sys.executable,
                "arguments": ["-c", "import time; time.sleep(5)"],
                "cwd": str(root),
                "timeout_seconds": 1,
            }, context)
            self.assertFalse(result["success"])
            self.assertEqual(result["failure_kind"], "timeout")
            self.assertTrue(result["timed_out"])

    def test_local_command_nonzero_exit_is_reported_as_failure(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            settings = make_settings(root / "data", (root,))
            context = SimpleNamespace(settings=settings)
            result = _run_command({
                "executable": sys.executable,
                "arguments": ["-c", "raise SystemExit(7)"],
                "cwd": str(root),
                "timeout_seconds": 10,
            }, context)

        self.assertFalse(result["success"])
        self.assertEqual(result["failure_kind"], "nonzero_exit")
        self.assertEqual(result["return_code"], 7)


if __name__ == "__main__":
    unittest.main()
