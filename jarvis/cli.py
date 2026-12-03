from __future__ import annotations

import argparse
import getpass
import json
import math
import os
import signal
import sys
import time
from dataclasses import replace
from pathlib import Path
from threading import Event
from typing import Any, Sequence
from urllib.parse import urlparse

from jarvis.agent import MissionRunner, MissionResult
from jarvis.autostart import AutoStartError, TASK_NAME, inspect_autostart, install_autostart, remove_autostart
from jarvis.config import ConfigError, Settings, initialize_config, load_settings, save_allowed_roots
from jarvis.models import ModelError, provider_names
from jarvis.memory import search_user_memories
from jarvis.privacy import PrivacyError
from jarvis.scheduler import run_watch_loop
from jarvis.storage import MissionRunBusyError, StateStore
from jarvis.folder_watches import capture_folder_snapshot, process_due_folder_watches, validate_watch_folder
from jarvis.tools.registry import Tool
from jarvis.tools.files import index_roots


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="jarvis", description="A local-first computer assistant with pluggable model providers.")
    parser.add_argument("--config", type=Path, help="Use a specific Jarvis config.json")
    sub = parser.add_subparsers(dest="command", required=True)

    init = sub.add_parser("init", help="Create a private local config and database folder")
    init.add_argument("--data-dir", type=Path, help="Override the default application data folder")
    init.set_defaults(handler=_init)

    doctor = sub.add_parser("doctor", help="Show local setup and provider readiness")
    doctor.set_defaults(handler=_doctor)

    providers = sub.add_parser("providers", help="List configured model backends")
    providers.add_argument(
        "--capabilities",
        action="store_true",
        help="Load configured adapters and show their declared protocol capabilities",
    )
    providers.set_defaults(handler=_providers)

    roots = sub.add_parser("roots", help="Manage folders Jarvis may access")
    root_actions = roots.add_subparsers(dest="roots_action", required=True)
    root_actions.add_parser("list", help="List granted roots").set_defaults(handler=_roots_list)
    root_actions.add_parser("drives", help="Show assigned Windows drives and current grant coverage").set_defaults(handler=_roots_drives)
    root_add = root_actions.add_parser("add", help="Grant a folder or drive")
    root_add.add_argument("path", type=Path)
    root_add.set_defaults(handler=_roots_add)
    root_remove = root_actions.add_parser("remove", help="Revoke a granted folder")
    root_remove.add_argument("path", type=Path)
    root_remove.set_defaults(handler=_roots_remove)

    files = sub.add_parser("files", help="Index and search granted local files")
    file_actions = files.add_subparsers(dest="files_action", required=True)
    index = file_actions.add_parser("index", help="Build or refresh the local search index")
    index.add_argument("--force", action="store_true", help="Re-read supported files even when size and timestamp are unchanged")
    index.set_defaults(handler=_files_index)
    file_actions.add_parser("status", help="Show the persisted local index size and coverage by root").set_defaults(handler=_files_status)
    search = file_actions.add_parser("search", help="Search indexed file names and contents")
    search.add_argument("query", nargs="+")
    search.add_argument("--limit", type=int, default=12)
    search.set_defaults(handler=_files_search)
    clear_index = file_actions.add_parser("clear-index", help="Remove the local file index and extracted search text")
    clear_index.set_defaults(handler=_files_clear_index)

    run = sub.add_parser("run", help="Start a Jarvis mission")
    run.add_argument("goal", nargs="+", help="What Jarvis should do")
    run.add_argument("--provider", help="Provider profile name; defaults to config.json default_provider")
    run.add_argument("--model", help="Override the configured model for this run")
    run.add_argument("--approve-cloud", action="store_true", help="Approve sending this mission and its context to an online provider")
    run.add_argument("--share-files", action="store_true", help="Allow local-file tools in this online mission; requires a separate flag")
    run.add_argument("--share-desktop", action="store_true", help="Allow desktop-state and desktop-action tools in this online mission")
    run.add_argument("--allow-web", action="store_true", help="Allow this mission to send minimized search queries and public HTTPS URLs to web hosts")
    run.add_argument("--use-memory", action="store_true", help="Allow a local mission to retrieve user-approved saved memories")
    run.add_argument("--share-memory", action="store_true", help="Allow selected saved memories to enter an online model mission")
    run.set_defaults(handler=_run)

    missions = sub.add_parser("missions", help="List saved local missions")
    missions.set_defaults(handler=_missions)
    mission_actions = missions.add_subparsers(dest="missions_action")
    mission_show = mission_actions.add_parser("show", help="Show a mission's status and recent activity without dumping its conversation")
    mission_show.add_argument("mission_id")
    mission_show.add_argument("--events", type=int, default=100, help="Maximum recent events to show (1-500)")
    mission_show.set_defaults(handler=_mission_show)
    mission_watch = mission_actions.add_parser(
        "watch",
        help="Stream bounded mission status and durable progress events without printing the conversation",
    )
    mission_watch.add_argument("mission_id")
    mission_watch.add_argument("--interval-seconds", type=float, default=1.0, help="Poll interval (0.2-60 seconds)")
    mission_watch.add_argument("--events", type=int, default=100, help="Maximum events per poll (1-500)")
    mission_watch.add_argument("--from-event-id", type=int, default=0, help="Resume after this durable event ID")
    mission_watch.add_argument("--once", action="store_true", help="Print one snapshot and exit, even if the mission is still running")
    mission_watch.add_argument("--timeout-seconds", type=float, default=0, help="Stop after this many seconds (0 means until terminal or Ctrl+C)")
    mission_watch.set_defaults(handler=_mission_watch)
    mission_evidence = mission_actions.add_parser("evidence", help="Show one validated, bounded tool-result receipt")
    mission_evidence.add_argument("mission_id")
    mission_evidence.add_argument("event_id", type=int)
    mission_evidence.add_argument("--max-chars", type=int, default=8_000, help="Maximum result characters to print (256-20000)")
    mission_evidence.set_defaults(handler=_mission_evidence)
    mission_delete = mission_actions.add_parser("delete", help="Delete a saved mission and its event history")
    mission_delete.add_argument("mission_id")
    mission_delete.set_defaults(handler=_mission_delete)

    memory = sub.add_parser("memory", help="Manage user-approved cross-mission memories")
    memory_actions = memory.add_subparsers(dest="memory_action", required=True)
    memory_list = memory_actions.add_parser("list", help="List saved memory titles and tags")
    memory_list.add_argument("--limit", type=int, default=50)
    memory_list.set_defaults(handler=_memory_list)
    memory_search = memory_actions.add_parser("search", help="Search saved memories locally")
    memory_search.add_argument("query", nargs="+")
    memory_search.add_argument("--limit", type=int, default=5)
    memory_search.set_defaults(handler=_memory_search)
    memory_show = memory_actions.add_parser("show", help="Read one saved memory")
    memory_show.add_argument("memory_id", type=int)
    memory_show.set_defaults(handler=_memory_show)
    memory_add = memory_actions.add_parser("add", help="Add a memory using a hidden terminal prompt")
    memory_add.add_argument("title")
    memory_add.add_argument("--tag", dest="tags", action="append", default=[])
    memory_add.set_defaults(handler=_memory_add)
    memory_replace = memory_actions.add_parser("replace", help="Replace a saved memory using a hidden terminal prompt")
    memory_replace.add_argument("memory_id", type=int)
    memory_replace.add_argument("title")
    memory_replace.add_argument("--tag", dest="tags", action="append", default=[])
    memory_replace.set_defaults(handler=_memory_replace)
    memory_delete = memory_actions.add_parser("delete", help="Delete a saved memory")
    memory_delete.add_argument("memory_id", type=int)
    memory_delete.add_argument("--yes", action="store_true", help="Confirm deletion without an interactive prompt")
    memory_delete.set_defaults(handler=_memory_delete)

    scheduler = sub.add_parser("scheduler", help="Inspect, dispatch, and watch scheduled mission continuations")
    schedule_actions = scheduler.add_subparsers(dest="scheduler_action", required=True)
    schedule_list = schedule_actions.add_parser("list", help="List scheduled mission continuations")
    schedule_list.add_argument("--limit", type=int, default=50)
    schedule_list.set_defaults(handler=_scheduler_list)
    run_due = schedule_actions.add_parser("run-due", help="Dispatch due continuations; call from an OS scheduler for background timing")
    run_due.add_argument("--limit", type=int, default=10)
    run_due.add_argument("--approve-cloud", action="store_true", help="Explicitly approve online mission context for this dispatch")
    run_due.add_argument("--allow-web", action="store_true", help="Explicitly allow public web research for this dispatch")
    run_due.add_argument("--use-memory", action="store_true", help="Allow local missions in this dispatch to retrieve saved memories")
    run_due.add_argument("--share-memory", action="store_true", help="Allow online missions in this dispatch to use saved memories")
    run_due.set_defaults(handler=_scheduler_run_due)
    watch = schedule_actions.add_parser(
        "watch",
        help="Keep checking the durable queue and dispatch due local continuations",
    )
    watch.add_argument("--interval-seconds", type=int, default=30)
    watch.add_argument("--limit", type=int, default=10)
    watch.set_defaults(handler=_scheduler_watch)
    autostart = schedule_actions.add_parser("autostart", help="Manage optional Windows logon start for the local-only watcher")
    autostart_actions = autostart.add_subparsers(dest="autostart_action", required=True)
    autostart_actions.add_parser("status", help="Inspect the Jarvis logon task").set_defaults(handler=_scheduler_autostart_status)
    autostart_actions.add_parser("install", help="Start the local-only watcher at this Windows user's logon").set_defaults(handler=_scheduler_autostart_install)
    autostart_actions.add_parser("remove", help="Remove the Jarvis logon task").set_defaults(handler=_scheduler_autostart_remove)
    schedule_cancel = schedule_actions.add_parser("cancel", help="Cancel one pending continuation")
    schedule_cancel.add_argument("schedule_id")
    schedule_cancel.set_defaults(handler=_scheduler_cancel)

    triggers = sub.add_parser("triggers", help="Manage opt-in event triggers")
    trigger_kinds = triggers.add_subparsers(dest="trigger_kind", required=True)
    folder_trigger = trigger_kinds.add_parser("folder", help="Watch one granted folder for direct file changes")
    folder_actions = folder_trigger.add_subparsers(dest="folder_action", required=True)
    folder_add = folder_actions.add_parser("add", help="Add a local-only read-only folder review trigger")
    folder_add.add_argument("path", type=Path)
    folder_add.add_argument("--provider", help="Configured local provider; defaults to the config's local default provider")
    folder_add.add_argument("--objective", required=True, help="What Jarvis should review when files change")
    folder_add.add_argument("--interval-seconds", type=int, default=300, help="Polling interval (60-3600 seconds)")
    folder_add.set_defaults(handler=_folder_trigger_add)
    folder_actions.add_parser("list", help="List saved folder triggers").set_defaults(handler=_folder_trigger_list)
    folder_pause = folder_actions.add_parser("pause", help="Pause a folder trigger")
    folder_pause.add_argument("watch_id")
    folder_pause.set_defaults(handler=_folder_trigger_pause)
    folder_resume = folder_actions.add_parser("resume", help="Resume a folder trigger and scan immediately")
    folder_resume.add_argument("watch_id")
    folder_resume.set_defaults(handler=_folder_trigger_resume)
    folder_remove = folder_actions.add_parser("remove", help="Remove a folder trigger")
    folder_remove.add_argument("watch_id")
    folder_remove.set_defaults(handler=_folder_trigger_remove)
    folder_due = folder_actions.add_parser("run-due", help="Run due folder reviews once using local read-only access")
    folder_due.add_argument("--limit", type=int, default=10)
    folder_due.set_defaults(handler=_folder_trigger_run_due)

    resume = sub.add_parser("resume", help="Continue a saved mission")
    resume.add_argument("mission_id")
    resume.add_argument("instruction", nargs="*")
    resume.add_argument("--approve-cloud", action="store_true", help="Approve sending this continuation and mission context to an online provider")
    resume.add_argument("--allow-web", action="store_true", help="Allow this continuation to send search queries and public HTTPS URLs to web hosts")
    resume.add_argument("--use-memory", action="store_true", help="Allow a local continuation to retrieve user-approved saved memories")
    resume.add_argument("--share-memory", action="store_true", help="Allow selected saved memories to enter an online model continuation")
    resume.set_defaults(handler=_resume)
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        return int(args.handler(args))
    except (ConfigError, ModelError, PrivacyError, OSError, ValueError, RuntimeError) as exc:
        print(f"Jarvis: {exc}", file=sys.stderr)
        return 2


def _init(args: argparse.Namespace) -> int:
    path = initialize_config(args.data_dir)
    print(f"Created {path}")
    print("Next: edit config.json to choose models, then run `jarvis doctor`.")
    return 0


def _settings(args: argparse.Namespace) -> Settings:
    return load_settings(args.config)


def _doctor(args: argparse.Namespace) -> int:
    settings = _settings(args)
    print(f"Config: {settings.config_path}")
    print(f"Data:   {settings.data_dir}")
    print(f"Granted file roots: {len(settings.allowed_roots)}")
    print(f"Available built-in adapters: {', '.join(provider_names())}")
    print(f"Web search: {settings.search_adapter}; endpoint={settings.search_base_url or '(built-in default)'}")
    for name, provider in settings.providers.items():
        key_ready = not provider.api_key_env or bool(os.environ.get(provider.api_key_env))
        model_ready = bool(provider.model) or provider.adapter == "opencode"
        configured = bool(provider.base_url and model_ready and key_ready)
        status = "configured" if configured else "needs config"
        parsed = urlparse(provider.base_url)
        endpoint = f"{parsed.scheme}://{parsed.netloc}" if parsed.netloc else "not set"
        print(f"  {name}: {status}; {provider.locality}; adapter={provider.adapter}; model={provider.model or '(not set)'}; endpoint={endpoint}")
        if configured:
            print("    connectivity: not probed by doctor")
        if provider.api_key_env and provider.locality == "online":
            print(f"    credential: {'set' if key_ready else 'missing'} in environment variable {provider.api_key_env}")
        if provider.adapter not in provider_names():
            print(f"    adapter plugin unavailable: install a package exposing the 'jarvis.model_adapters' entry point")
    print("Privacy: prompts only go to an online profile when you pass --approve-cloud; local file/desktop tools need separate flags.")
    return 0


def _providers(args: argparse.Namespace) -> int:
    settings = _settings(args)
    show_capabilities = getattr(args, "capabilities", False)
    if show_capabilities:
        from jarvis.models import create_provider
        from jarvis.models.base import provider_capabilities

    def support(value: bool | None, *, yes: str = "yes", no: str = "no") -> str:
        return yes if value is True else no if value is False else "unknown"

    print(f"Default: {settings.default_provider}")
    for name, provider in settings.providers.items():
        print(f"{name:14} {provider.locality:6} {provider.adapter:20} model={provider.model or '(not set)'}")
        if show_capabilities:
            try:
                capabilities = provider_capabilities(create_provider(provider))
            except Exception as exc:
                print(f"  capabilities: unavailable ({type(exc).__name__})")
                continue

            print(
                "  capabilities: "
                f"protocol={capabilities.protocol}; "
                f"tool_calls={capabilities.tool_calling_mode}; "
                f"images={support(capabilities.image_input)}; "
                f"output_limit={support(capabilities.output_token_limit, yes='mapped', no='unavailable')}; "
                f"usage={support(capabilities.usage_reporting, yes='normalized', no='unavailable')}; "
                f"streaming={support(capabilities.streaming)}; "
                f"request_cancellation={support(capabilities.request_cancellation)}"
            )
    return 0


def _roots_list(args: argparse.Namespace) -> int:
    for root in _settings(args).allowed_roots:
        print(root)
    return 0


def _roots_drives(args: argparse.Namespace) -> int:
    settings = _settings(args)
    drives = _logical_drive_roots()
    result = []
    for drive in drives:
        fully_granted, granted_roots = _drive_scope(drive, settings.allowed_roots)
        result.append({
            "path": str(drive),
            "fully_granted": fully_granted,
            "granted_roots": granted_roots,
        })
    payload: dict[str, Any] = {"drives": result, "count": len(result)}
    if os.name != "nt":
        payload["note"] = "Drive-letter discovery is available only on Windows."
    print(json.dumps(payload, ensure_ascii=False, indent=2))
    return 0


def _logical_drive_roots() -> list[Path]:
    if os.name != "nt":
        return []
    mask = _windows_logical_drive_mask()
    if mask == 0:
        raise OSError("Windows GetLogicalDrives returned no drive letters.")
    return _drive_roots_from_mask(mask)


def _windows_logical_drive_mask() -> int:
    import ctypes
    from ctypes import wintypes

    kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
    kernel32.GetLogicalDrives.argtypes = ()
    kernel32.GetLogicalDrives.restype = wintypes.DWORD
    mask = int(kernel32.GetLogicalDrives())
    if mask == 0:
        error = ctypes.get_last_error()
        raise OSError(error, "Windows GetLogicalDrives call failed.")
    return mask


def _drive_roots_from_mask(mask: int) -> list[Path]:
    return [Path(f"{chr(ord('A') + index)}:\\") for index in range(26) if mask & (1 << index)]


def _drive_scope(drive: Path, roots: tuple[Path, ...]) -> tuple[bool, list[str]]:
    drive_path = os.path.normcase(os.path.abspath(str(drive)))
    drive_name = os.path.normcase(os.path.splitdrive(drive_path)[0])
    related: list[str] = []
    fully_granted = False
    for root in roots:
        root_path = os.path.normcase(os.path.abspath(str(root)))
        if os.path.normcase(os.path.splitdrive(root_path)[0]) != drive_name:
            continue
        related.append(str(root))
        try:
            common = os.path.commonpath([drive_path, root_path])
        except ValueError:
            continue
        if common == root_path:
            fully_granted = True
    return fully_granted, related


def _roots_add(args: argparse.Namespace) -> int:
    settings = _settings(args)
    path = args.path.expanduser().resolve()
    if not path.exists() or not path.is_dir():
        raise ValueError(f"Folder does not exist: {path}")
    roots = list(settings.allowed_roots) + [path]
    save_allowed_roots(settings, roots)
    print(f"Granted: {path}")
    return 0


def _roots_remove(args: argparse.Namespace) -> int:
    settings = _settings(args)
    path = args.path.expanduser().resolve()
    roots = [root for root in settings.allowed_roots if os.path.normcase(str(root)) != os.path.normcase(str(path))]
    if len(roots) == len(settings.allowed_roots):
        raise ValueError(f"That exact root is not granted: {path}")
    save_allowed_roots(settings, roots)
    with StateStore(settings.database_path) as store:
        removed_records = store.remove_index_root(path)
    print(f"Revoked: {path}")
    print(f"Removed {removed_records} cached file records for that indexed root.")
    return 0


def _files_index(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        totals = index_roots(
            settings,
            store,
            lambda root, count, changed: print(f"{root}: scanned {count}; {changed} changed", end="\r", flush=True),
            force=args.force,
        )
    print("\nIndex complete: " + json.dumps(totals, separators=(",", ":")))
    return 0


def _files_status(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        status = store.file_index_status()
    print(json.dumps(status, ensure_ascii=False, indent=2))
    return 0


def _files_search(args: argparse.Namespace) -> int:
    settings = _settings(args)
    query = " ".join(args.query)
    with StateStore(settings.database_path) as store:
        result = store.search_files(query, max(1, min(args.limit, 100)), settings.allowed_roots, settings.excluded_directories)
    print(json.dumps({"query": query, "count": len(result), "results": result}, ensure_ascii=False, indent=2))
    return 0


def _files_clear_index(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        count = store.clear_file_index()
    print(f"Removed {count} file records and extracted search text. Run `jarvis files index` to rebuild it.")
    return 0


def _memory_list(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        memories = store.list_user_memories(args.limit)
    print(json.dumps([
        {
            "memory_id": item["id"],
            "title": item["title"],
            "tags": item["tags"],
            "updated_at": item["updated_at"],
            "revision": item["revision"],
        }
        for item in memories
    ], ensure_ascii=False, indent=2))
    return 0


def _memory_search(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        memories = search_user_memories(store, " ".join(args.query), args.limit)
    print(json.dumps(memories, ensure_ascii=False, indent=2))
    return 0


def _memory_show(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        memory = store.get_user_memory(args.memory_id)
    if memory is None:
        raise ValueError(f"Memory {args.memory_id} was not found.")
    print(json.dumps(memory, ensure_ascii=False, indent=2))
    return 0


def _memory_add(args: argparse.Namespace) -> int:
    if not sys.stdin.isatty():
        raise ValueError("Adding memory requires an interactive terminal so its text is not echoed or passed as a command argument.")
    try:
        content = getpass.getpass("Memory text (hidden): ")
    except EOFError as exc:
        raise ValueError("Memory input ended; nothing was saved.") from exc
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        memory_id = store.add_user_memory(args.title, content, args.tags)
    print(f"Saved memory {memory_id}: {args.title.strip()}")
    return 0


def _memory_replace(args: argparse.Namespace) -> int:
    if not sys.stdin.isatty():
        raise ValueError("Replacing memory requires an interactive terminal so its text is not echoed or passed as a command argument.")
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        current = store.get_user_memory(args.memory_id)
        if current is None:
            raise ValueError(f"Memory {args.memory_id} was not found.")
        try:
            content = getpass.getpass("Replacement memory text (hidden): ")
        except EOFError as exc:
            raise ValueError("Memory input ended; nothing was changed.") from exc
        try:
            answer = input(f"Replace memory {args.memory_id} ({current['title']!r}) with this hidden text? [y/N] ").strip().casefold()
        except EOFError:
            answer = ""
        if answer not in {"y", "yes"}:
            print("Memory was kept.")
            return 0
        replaced = store.replace_user_memory(
            args.memory_id, args.title, content, args.tags, expected_revision=current["revision"]
        )
    if not replaced:
        raise ValueError("The memory changed during replacement; read it again and retry.")
    print(f"Replaced memory {args.memory_id}: {args.title.strip()}")
    return 0


def _memory_delete(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        memory = store.get_user_memory(args.memory_id)
        if memory is None:
            raise ValueError(f"Memory {args.memory_id} was not found.")
        if not args.yes:
            if not sys.stdin.isatty():
                raise ValueError("Memory deletion needs an interactive confirmation or the explicit --yes flag.")
            try:
                answer = input(f"Delete memory {args.memory_id} ({memory['title']!r})? [y/N] ").strip().casefold()
            except EOFError:
                answer = ""
            if answer not in {"y", "yes"}:
                print("Memory was kept.")
                return 0
            deleted = store.delete_user_memory(args.memory_id, expected_revision=memory["revision"])
            if not deleted:
                raise ValueError("The memory changed during deletion; read it again and retry.")
    print(f"Deleted memory {args.memory_id}.")
    return 0


def _validate_memory_flags(args: argparse.Namespace, locality: str) -> None:
    if args.use_memory and args.share_memory:
        raise PrivacyError("Choose --use-memory for a local profile or --share-memory for an online profile, not both.")
    if args.use_memory and locality != "local":
        raise PrivacyError("--use-memory is for local model profiles; use --share-memory to send selected memories to an online profile.")
    if args.share_memory and locality != "online":
        raise PrivacyError("--share-memory applies only to an online model profile.")


def _run(args: argparse.Namespace) -> int:
    settings = _settings(args)
    provider_name = args.provider or settings.default_provider
    provider_settings = settings.providers.get(provider_name)
    if provider_settings is None:
        raise ValueError(f"Provider {provider_name!r} is not configured. Choose one of: {', '.join(settings.providers)}")
    _validate_memory_flags(args, provider_settings.locality)
    if args.model:
        provider_settings = replace(provider_settings, model=args.model)
    if not provider_settings.model and provider_settings.adapter != "opencode":
        raise ValueError(f"Set a model name for provider {provider_name!r} in {settings.config_path} or pass --model.")
    if provider_settings.locality == "online":
        if not args.approve_cloud:
            raise PrivacyError("This provider is online. Rerun with --approve-cloud to send the mission prompt and context, and add --share-files or --share-desktop only if that data may also be shared.")
        host = urlparse(provider_settings.base_url).hostname or provider_settings.base_url
        print(f"Online-profile approval active: mission prompts and model context may be relayed by {provider_name} (endpoint: {host}).")
        if args.share_files:
            print("Local file search/read tools are enabled for this online mission.")
        if args.share_desktop:
            print("Desktop state and control tools are enabled for this online mission.")
        if args.share_memory:
            print("Selected user-approved memories may be sent to this online provider.")
    elif args.use_memory:
        print("User-approved cross-mission memory tools are enabled for this local mission.")
    if args.allow_web:
        print("Web research enabled: minimized queries and requested public HTTPS URLs go to public web hosts; web tools do not send local files or desktop state.")

    with StateStore(settings.database_path) as store:
        runner = MissionRunner(settings, store, provider_name, provider_settings, _approval_prompt)
        result = runner.start(
            " ".join(args.goal),
            approve_cloud_prompt=args.approve_cloud,
            share_files=args.share_files,
            share_desktop=args.share_desktop,
            allow_web=args.allow_web,
            use_memory=args.use_memory,
            share_memory=args.share_memory,
        )
    _print_result(result)
    return 0 if result.status == "completed" else 1


def _missions(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        items = store.list_missions()
    for item in items:
        goal = item["goal"].replace("\n", " ")
        print(f"{item['id']}  {item['status']:9} {item['provider']:12} {goal[:120]}")
    return 0


def _mission_show(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        mission = store.load_mission(args.mission_id)
        if not mission:
            raise ValueError(f"Mission {args.mission_id!r} was not found.")
        events = store.list_mission_events(args.mission_id, args.events)
        model_budget = store.get_mission_model_budget(
            args.mission_id,
            settings.max_mission_model_tokens,
            settings.max_mission_model_requests,
        )
    print(json.dumps({
        "mission": {
            "id": mission["id"],
            "goal": mission["goal"],
            "provider": mission["provider"],
            "status": mission["status"],
            "privacy": mission["privacy"],
            "plan": mission["plan"],
            "model_budget": model_budget,
        },
        "events": events,
        "memory_retrievals": _mission_memory_retrievals(events),
        "events_returned": len(events),
        "events_limit": max(1, min(int(args.events), 500)),
    }, ensure_ascii=False, indent=2))
    return 0


_MISSION_TERMINAL_STATUSES = {"completed", "failed", "paused"}


def _mission_watch(args: argparse.Namespace) -> int:
    if (
        not isinstance(args.interval_seconds, (int, float))
        or isinstance(args.interval_seconds, bool)
        or not math.isfinite(args.interval_seconds)
        or not 0.2 <= args.interval_seconds <= 60
    ):
        raise ValueError("--interval-seconds must be between 0.2 and 60.")
    if type(args.events) is not int or not 1 <= args.events <= 500:
        raise ValueError("--events must be between 1 and 500.")
    if type(args.from_event_id) is not int or args.from_event_id < 0:
        raise ValueError("--from-event-id must be a non-negative integer.")
    if (
        not isinstance(args.timeout_seconds, (int, float))
        or isinstance(args.timeout_seconds, bool)
        or not math.isfinite(args.timeout_seconds)
        or args.timeout_seconds < 0
        or args.timeout_seconds > 86_400
    ):
        raise ValueError("--timeout-seconds must be between 0 and 86400.")

    settings = _settings(args)
    cursor = args.from_event_id
    started = time.monotonic()
    first_poll = True
    try:
        while True:
            with StateStore(settings.database_path) as store:
                mission = store.load_mission(args.mission_id)
                if not mission:
                    raise ValueError(f"Mission {args.mission_id!r} was not found.")
                events = store.list_mission_events_after(args.mission_id, cursor, args.events)
                snapshot = {
                    "mission_id": mission["id"],
                    "status": mission["status"],
                    "provider": mission["provider"],
                    "goal": mission["goal"][:500],
                    "plan": _watch_plan_summary(mission["plan"]),
                    "updated_at": _mission_updated_at(events),
                    "terminal": mission["status"] in _MISSION_TERMINAL_STATUSES,
                }
            if first_poll or events:
                print(json.dumps({"type": "snapshot", **snapshot}, ensure_ascii=False), flush=True)
            for event in events:
                cursor = max(cursor, int(event["id"]))
                print(json.dumps({"type": "event", **_watch_event(event)}, ensure_ascii=False), flush=True)
            first_poll = False
            if snapshot["terminal"] or args.once:
                return 0
            if args.timeout_seconds and time.monotonic() - started >= args.timeout_seconds:
                print(json.dumps({"type": "watch_stopped", "reason": "timeout", "last_event_id": cursor}, ensure_ascii=False), flush=True)
                return 0
            time.sleep(args.interval_seconds)
    except KeyboardInterrupt:
        print(json.dumps({"type": "watch_stopped", "reason": "user_interrupt", "last_event_id": cursor}, ensure_ascii=False), flush=True)
        return 0


def _mission_updated_at(events: list[dict[str, Any]]) -> str | None:
    return str(events[-1]["created_at"]) if events else None


def _mission_memory_retrievals(events: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Summarize which saved memory revisions were returned during a mission."""
    retrievals: dict[int, dict[str, Any]] = {}
    for event in events:
        if event.get("kind") != "memory_context_accessed":
            continue
        details = event.get("details") if isinstance(event.get("details"), dict) else {}
        tool = details.get("tool")
        refs = details.get("memory_refs")
        if not isinstance(tool, str) or not isinstance(refs, list):
            continue
        for ref in refs[:50]:
            if not isinstance(ref, dict):
                continue
            memory_id = ref.get("memory_id")
            revision = ref.get("revision")
            if type(memory_id) is not int or memory_id < 1 or type(revision) is not int or revision < 1:
                continue
            item = retrievals.setdefault(memory_id, {
                "memory_id": memory_id,
                "revision": revision,
                "accesses": [],
            })
            item["revision"] = revision
            item["accesses"].append({"event_id": int(event["id"]), "tool": tool})
    return list(retrievals.values())


def _watch_plan_summary(plan: dict[str, Any]) -> dict[str, Any]:
    steps = []
    for step in plan.get("steps", [])[:32]:
        if not isinstance(step, dict):
            continue
        steps.append({
            "id": str(step.get("id", "")),
            "title": str(step.get("title", ""))[:160],
            "status": str(step.get("status", "pending")),
            "note": str(step.get("note", ""))[:300],
            "evidence_event_ids": [int(item) for item in step.get("evidence_event_ids", []) if isinstance(item, int)][:8],
        })
    return {"revision": int(plan.get("revision", 0)), "steps": steps}


def _watch_event(event: dict[str, Any]) -> dict[str, Any]:
    """Expose operational event metadata without conversation text or tool arguments."""
    details = event.get("details") if isinstance(event.get("details"), dict) else {}
    kind = str(event.get("kind", ""))
    allowed_keys = {
        "provider", "locality", "web_access_approved", "memory_access_approved", "memory_shared_for_cloud",
        "round", "tool_calls", "usage", "tool", "call_id", "sensitivity", "result_type", "error_type",
        "reason", "omitted_turns", "omitted_images", "estimated_input_tokens", "input_budget_tokens",
        "name", "status", "tools_used", "artifacts", "resuming", "workers", "step_id", "revision",
        "evidence_event_ids", "decision", "effect_state", "previous_state",
        "memory_refs",
    }
    safe_details: dict[str, Any] = {}
    for key in allowed_keys:
        value = details.get(key)
        if value is None:
            continue
        if key == "usage" and isinstance(value, dict):
            safe_details[key] = {str(k): int(v) for k, v in value.items() if isinstance(v, int) and not isinstance(v, bool)}
        elif key == "memory_refs" and isinstance(value, list):
            safe_details[key] = [
                {"memory_id": item["memory_id"], "revision": item["revision"]}
                for item in value[:50]
                if isinstance(item, dict)
                and type(item.get("memory_id")) is int and item["memory_id"] > 0
                and type(item.get("revision")) is int and item["revision"] > 0
            ]
        elif key in {"tools_used", "artifacts", "workers", "evidence_event_ids"} and isinstance(value, list):
            safe_details[key] = [str(item)[:200] for item in value[:16]]
        elif isinstance(value, (str, int, float, bool)):
            safe_details[key] = str(value)[:500] if isinstance(value, str) else value
    return {"id": int(event["id"]), "created_at": event["created_at"], "kind": kind, "details": safe_details}


def _mission_evidence(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        evidence = store.load_mission_evidence(args.mission_id, args.event_id, args.max_chars)
    print(json.dumps(evidence, ensure_ascii=False, indent=2))
    return 0


def _mission_delete(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        deleted = store.delete_mission(args.mission_id)
    if not deleted:
        raise ValueError(f"Mission {args.mission_id!r} was not found.")
    print(f"Deleted mission {args.mission_id} and its local event history.")
    return 0


def _folder_trigger_add(args: argparse.Namespace) -> int:
    settings = _settings(args)
    provider_name = args.provider or settings.default_provider
    provider_settings = settings.providers.get(provider_name)
    if provider_settings is None or provider_settings.locality != "local":
        raise PrivacyError("Folder triggers require a configured local provider. Select one with --provider.")
    if type(args.interval_seconds) is not int or not 60 <= args.interval_seconds <= 3_600:
        raise ValueError("--interval-seconds must be between 60 and 3600.")
    folder = validate_watch_folder(args.path, settings)
    snapshot = capture_folder_snapshot(folder)
    with StateStore(settings.database_path) as store:
        watch = store.create_folder_watch(
            str(folder), provider_name, args.objective, args.interval_seconds, snapshot
        )
    print(f"Added local folder trigger {watch['id']} for {folder}.")
    print(f"Objective: {args.objective}")
    print(f"Scans direct regular files every {args.interval_seconds} seconds; baseline contains {len(snapshot['files'])} file(s).")
    print("It starts only while `jarvis scheduler watch` or the optional local-only autostart watcher is running.")
    print("Triggered missions use the selected local model and read-only folder listing/file reading. No web, memory, desktop, commands, or write tools are available.")
    return 0


def _folder_trigger_list(_args: argparse.Namespace) -> int:
    settings = _settings(_args)
    with StateStore(settings.database_path) as store:
        watches = store.list_folder_watches()
        if not watches:
            print("No saved folder triggers.")
            return 0
        for watch in watches:
            config = watch["config"]
            error = f" error={json.dumps(watch['last_error'], ensure_ascii=False)}" if watch.get("last_error") else ""
            last_mission = f" last_mission={watch['last_mission_id']}" if watch.get("last_mission_id") else ""
            last_result = ""
            if watch.get("last_mission_id"):
                mission = store.load_mission(str(watch["last_mission_id"]))
                if mission:
                    final_text = next(
                        (str(message.get("content", "")).strip() for message in reversed(mission["messages"])
                         if message.get("role") == "assistant" and isinstance(message.get("content"), str) and message.get("content", "").strip()),
                        "",
                    )
                    if final_text:
                        last_result = f" result={json.dumps(final_text[:600], ensure_ascii=False)}"
            print(
                f"{watch['id']}  {watch['status']:6}  next_scan={watch['next_scan_at']}  "
                f"provider={config['provider_name']} folder={json.dumps(config['folder'], ensure_ascii=False)} "
                f"objective={json.dumps(config['objective'], ensure_ascii=False)}{last_mission}{last_result}{error}"
            )
    return 0


def _folder_trigger_status(args: argparse.Namespace, status: str) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        changed = store.set_folder_watch_status(args.watch_id, status)
    if not changed:
        raise ValueError(f"Folder trigger {args.watch_id!r} was not found.")
    note = " An already claimed review may finish." if status == "paused" else " The next scan is scheduled now."
    print(f"Folder trigger {args.watch_id} is {status}.{note}")
    return 0


def _folder_trigger_pause(args: argparse.Namespace) -> int:
    return _folder_trigger_status(args, "paused")


def _folder_trigger_resume(args: argparse.Namespace) -> int:
    return _folder_trigger_status(args, "active")


def _folder_trigger_remove(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        removed = store.delete_folder_watch(args.watch_id)
    if not removed:
        raise ValueError(f"Folder trigger {args.watch_id!r} was not found.")
    print(f"Removed folder trigger {args.watch_id}. A review already running may finish; future scans are stopped.")
    return 0


def _folder_trigger_run_due(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        outcomes = process_due_folder_watches(settings, store, limit=args.limit, report=print)
    if not outcomes:
        print("No folder triggers are due.")
    else:
        print(f"Processed {len(outcomes)} due folder trigger(s).")
    return 0


def _scheduler_run_folder_watches(args: argparse.Namespace) -> int:
    settings = _settings(args)
    quiet = bool(getattr(args, "quiet", False))
    with StateStore(settings.database_path) as store:
        outcomes = process_due_folder_watches(
            settings,
            store,
            limit=args.limit,
            stop_event=getattr(args, "stop_event", None),
            report=print,
        )
    if outcomes and not quiet:
        print(f"Processed {len(outcomes)} due folder trigger(s).")
    return 0


def _scheduler_list(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        schedules = store.list_mission_schedules(args.limit, include_instruction=True)
    if not schedules:
        print("No scheduled mission continuations.")
        return 0
    for item in schedules:
        result = f" result={item['result_status']}" if item.get("result_status") else ""
        if item["status"] == "delivered" and not item.get("result_status"):
            result = " result=unknown"
        error = f" error={json.dumps(item['last_error'][:300], ensure_ascii=False)}" if item.get("last_error") else ""
        instruction = json.dumps(item.get("instruction", "")[:120], ensure_ascii=False)
        repeat = ""
        if item.get("repeat_interval_seconds") is not None:
            repeat = (
                f" repeat={item['repeat_interval_seconds']}s"
                f" remaining={item['remaining_repeats']} occurrence={item['occurrences']}"
            )
        print(f"{item['id']}  {item['due_at']}  {item['status']:9} mission={item['mission_id']}{result}{repeat} task={instruction}{error}")
    return 0


def _scheduler_run_due(args: argparse.Namespace) -> int:
    settings = _settings(args)
    processed = 0
    if args.use_memory and args.share_memory:
        raise PrivacyError("Choose --use-memory for local profiles or --share-memory for online profiles, not both.")
    if args.allow_web:
        print("Web research enabled for this dispatch: minimized queries and requested public HTTPS URLs may be sent to public web hosts.")
    if args.use_memory:
        print("Local scheduled missions may retrieve user-approved memory during this dispatch.")
    if args.share_memory:
        print("Selected user-approved memories may be sent to online providers during this dispatch.")
    with StateStore(settings.database_path) as store:
        due_schedules = store.list_due_mission_schedules(limit=args.limit)
        if not due_schedules:
            if not getattr(args, "quiet", False):
                print("No due scheduled continuations.")
            return 0
        for item in due_schedules:
            stop_event = getattr(args, "stop_event", None)
            if stop_event is not None and stop_event.is_set():
                break
            mission = store.load_mission(item["mission_id"])
            if not mission:
                print(f"{item['id']}: mission was deleted; skipping.")
                continue
            provider_name = mission["provider"]
            provider_settings = settings.providers.get(provider_name)
            saved_locality = str(mission["privacy"].get("locality", ""))
            if getattr(args, "local_only", False) and (
                saved_locality == "online" or (provider_settings is not None and provider_settings.locality != "local")
            ):
                continue
            if not provider_settings:
                print(f"{item['id']}: provider {provider_name!r} is not configured; leaving pending.")
                continue
            try:
                _validate_memory_flags(args, provider_settings.locality)
            except PrivacyError as exc:
                print(f"{item['id']}: {exc}; leaving pending.")
                continue
            saved_locality = str(mission["privacy"].get("locality", provider_settings.locality))
            if saved_locality != provider_settings.locality:
                print(f"{item['id']}: provider locality changed since the mission was saved; leaving pending for manual review.")
                continue
            if provider_settings.locality == "online" and not args.approve_cloud:
                print(f"{item['id']}: online context needs fresh approval; rerun with --approve-cloud or use `jarvis resume {mission['id']} --approve-cloud`.")
                continue
            if not provider_settings.model and provider_settings.adapter != "opencode":
                print(f"{item['id']}: provider {provider_name!r} has no model configured; leaving pending.")
                continue
            if provider_settings.locality == "online":
                host = urlparse(provider_settings.base_url).hostname or provider_settings.base_url
                print(f"This scheduled continuation sends mission context to {provider_name} ({host}).")
                if mission["privacy"].get("files_approved_for_cloud"):
                    print("This mission's saved grant also allows local file results to be sent to the provider.")
                if mission["privacy"].get("desktop_approved_for_cloud"):
                    print("This mission's saved grant also allows desktop UI details and screenshots to be sent to the provider.")
                if args.share_memory:
                    print("Selected user-approved memories may be sent to the provider for this continuation.")
                if not sys.stdin.isatty():
                    print(f"{item['id']}: no interactive approval channel is available; leaving pending.")
                    continue
                try:
                    confirmed = input("Approve this online continuation and the listed sharing grants now? [y/N] ").strip().casefold() in {"y", "yes"}
                except EOFError:
                    confirmed = False
                if not confirmed:
                    print(f"{item['id']}: online continuation declined; leaving pending.")
                    continue

            schedule = store.claim_due_mission_schedule(item["id"])
            if not schedule:
                print(f"{item['id']}: mission is already running or another dispatcher owns it; skipping.")
                continue
            try:
                runner = MissionRunner(settings, store, provider_name, provider_settings, _approval_prompt)
                result = runner.resume(
                    mission["id"],
                    schedule["instruction"],
                    approve_cloud_prompt=args.approve_cloud,
                    schedule_id=schedule["id"],
                    schedule_claim_token=schedule["claim_token"],
                    allow_web=args.allow_web,
                    use_memory=args.use_memory,
                    share_memory=args.share_memory,
                )
                store.finish_mission_schedule(schedule["id"], result.status)
                _print_result(result)
            except MissionRunBusyError:
                store.release_mission_schedule_claim(schedule["id"], schedule["claim_token"])
                print(f"{item['id']}: another Jarvis run owns this mission; the continuation remains pending.")
            except Exception as exc:
                store.fail_mission_schedule(schedule["id"], schedule["claim_token"], f"{type(exc).__name__}: {str(exc)}")
                print(f"{item['id']}: dispatch failed: {type(exc).__name__}: {str(exc)[:500]}", file=sys.stderr)
            processed += 1
    if not getattr(args, "quiet", False) or processed:
        print(f"Processed {processed} due scheduled continuation(s).")
    return 0


def _scheduler_watch(args: argparse.Namespace) -> int:
    if type(args.interval_seconds) is not int or not 5 <= args.interval_seconds <= 3_600:
        raise ValueError("--interval-seconds must be between 5 and 3600.")
    if type(args.limit) is not int or not 1 <= args.limit <= 50:
        raise ValueError("--limit must be between 1 and 50.")

    dispatch_args = argparse.Namespace(
        config=args.config,
        limit=args.limit,
        approve_cloud=False,
        allow_web=False,
        use_memory=False,
        share_memory=False,
        local_only=True,
        quiet=True,
    )
    stop_event = Event()
    dispatch_args.stop_event = stop_event
    previous_sigint = signal.getsignal(signal.SIGINT)

    def request_stop(_signal_number, _frame) -> None:
        stop_event.set()

    signal.signal(signal.SIGINT, request_stop)

    def report_error(exc: Exception) -> None:
        print(
            f"Scheduler watch cycle failed ({type(exc).__name__}); it will retry after the next interval.",
            file=sys.stderr,
        )

    print(
        f"Watching for due local continuations and folder triggers every {args.interval_seconds} seconds. "
        "Folder-trigger missions use only local models and read-only tools. Online missions stay queued for fresh interactive approval. "
        "Ctrl+C stops after the active mission returns."
    )

    def dispatch_local_work() -> None:
        _scheduler_run_due(dispatch_args)
        _scheduler_run_folder_watches(dispatch_args)

    try:
        cycles = run_watch_loop(
            dispatch_local_work,
            stop_event,
            args.interval_seconds,
            report_error,
        )
    except KeyboardInterrupt:
        print("Scheduler watch stopped.")
        return 0
    finally:
        signal.signal(signal.SIGINT, previous_sigint)
    print(f"Scheduler watch stopped after {cycles} poll cycle(s).")
    return 0


def _scheduler_autostart_status(_args: argparse.Namespace) -> int:
    status = inspect_autostart()
    if not status.exists:
        print("Windows logon auto-start is not installed.")
    elif status.managed_by_jarvis:
        print(f"Windows logon auto-start is installed for the local-only watcher ({TASK_NAME}).")
    else:
        print(f"The task name {TASK_NAME!r} is used by another task; Jarvis will not modify it.")
    return 0


def _scheduler_autostart_install(args: argparse.Namespace) -> int:
    settings = _settings(args)
    if not any(provider.locality == "local" for provider in settings.providers.values()):
        raise AutoStartError("Configure at least one local model provider before installing the logon watcher.")
    install_autostart(settings.config_path, settings.data_dir)
    print(f"Installed the current-user Windows logon task ({TASK_NAME}).")
    print("It runs only `scheduler watch`: online missions stay pending for fresh interactive approval, with no web or memory grant.")
    print("Use `jarvis scheduler autostart remove` to remove it.")
    return 0


def _scheduler_autostart_remove(_args: argparse.Namespace) -> int:
    removed = remove_autostart()
    if removed:
        print("Removed the Jarvis Windows logon task.")
    else:
        print("The Jarvis Windows logon task is not installed.")
    return 0


def _scheduler_cancel(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        cancelled = store.cancel_mission_schedule(args.schedule_id)
    if not cancelled:
        raise ValueError("That schedule was not found or is no longer pending.")
    print(f"Cancelled scheduled continuation {args.schedule_id}.")
    return 0


def _resume(args: argparse.Namespace) -> int:
    settings = _settings(args)
    with StateStore(settings.database_path) as store:
        mission = store.load_mission(args.mission_id)
        if not mission:
            raise ValueError(f"Mission {args.mission_id!r} was not found.")
        provider_name = mission["provider"]
        provider_settings = settings.providers.get(provider_name)
        if not provider_settings:
            raise ValueError(f"Provider {provider_name!r} used by this mission is no longer configured.")
        _validate_memory_flags(args, provider_settings.locality)
        if provider_settings.locality == "online" and not args.approve_cloud:
            raise PrivacyError("Resuming this mission sends its prior context and continuation to an online provider. Rerun with --approve-cloud.")
        if provider_settings.locality == "online":
            host = urlparse(provider_settings.base_url).hostname or provider_settings.base_url
            print(f"Online-profile approval active: this mission context may be relayed by {provider_name} (endpoint: {host}).")
        if args.allow_web:
            print("Web research enabled: minimized queries and requested public HTTPS URLs go to public web hosts; web tools do not send local files or desktop state.")
        if args.share_memory:
            print("Selected user-approved memories may be sent to this online provider.")
        elif args.use_memory:
            print("User-approved cross-mission memory tools are enabled for this local continuation.")
        runner = MissionRunner(settings, store, provider_name, provider_settings, _approval_prompt)
        result = runner.resume(
            args.mission_id,
            " ".join(args.instruction).strip() or None,
            approve_cloud_prompt=args.approve_cloud,
            allow_web=args.allow_web,
            use_memory=args.use_memory,
            share_memory=args.share_memory,
        )
    _print_result(result)
    return 0 if result.status == "completed" else 1


def _approval_prompt(tool: Tool, arguments: dict[str, Any]) -> bool:
    print("\nJarvis requests approval for an action:")
    print(f"  Tool: {tool.name}")
    preview = json.dumps(arguments, ensure_ascii=False, indent=2)
    preview_limit = 32_000 if tool.name.startswith("memory.") else 5_000
    print("  Arguments: " + preview[:preview_limit])
    if len(preview) > preview_limit:
        print("  [approval details truncated]")
    if not sys.stdin.isatty():
        print("  Denied: no interactive approval channel is available.")
        return False
    try:
        return input("Approve this action? [y/N] ").strip().casefold() in {"y", "yes"}
    except EOFError:
        return False


def _print_result(result: MissionResult) -> None:
    print(f"\n[{result.status}] {result.text}")
    print(f"Mission: {result.mission_id} | model rounds: {result.model_rounds} | tool calls: {result.tool_calls} | elapsed: {result.elapsed_seconds:.1f}s")


if __name__ == "__main__":
    raise SystemExit(main())
