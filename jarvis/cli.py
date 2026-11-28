from __future__ import annotations

import argparse
import json
import os
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any, Sequence
from urllib.parse import urlparse

from jarvis.agent import MissionRunner, MissionResult
from jarvis.config import ConfigError, Settings, initialize_config, load_settings, save_allowed_roots
from jarvis.models import ModelError, provider_names
from jarvis.privacy import PrivacyError
from jarvis.storage import MissionRunBusyError, StateStore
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
    run.set_defaults(handler=_run)

    missions = sub.add_parser("missions", help="List saved local missions")
    missions.set_defaults(handler=_missions)
    mission_actions = missions.add_subparsers(dest="missions_action")
    mission_show = mission_actions.add_parser("show", help="Show a mission's status and recent activity without dumping its conversation")
    mission_show.add_argument("mission_id")
    mission_show.add_argument("--events", type=int, default=100, help="Maximum recent events to show (1-500)")
    mission_show.set_defaults(handler=_mission_show)
    mission_evidence = mission_actions.add_parser("evidence", help="Show one validated, bounded tool-result receipt")
    mission_evidence.add_argument("mission_id")
    mission_evidence.add_argument("event_id", type=int)
    mission_evidence.add_argument("--max-chars", type=int, default=8_000, help="Maximum result characters to print (256-20000)")
    mission_evidence.set_defaults(handler=_mission_evidence)
    mission_delete = mission_actions.add_parser("delete", help="Delete a saved mission and its event history")
    mission_delete.add_argument("mission_id")
    mission_delete.set_defaults(handler=_mission_delete)

    scheduler = sub.add_parser("scheduler", help="Inspect and dispatch scheduled local mission continuations")
    schedule_actions = scheduler.add_subparsers(dest="scheduler_action", required=True)
    schedule_list = schedule_actions.add_parser("list", help="List scheduled mission continuations")
    schedule_list.add_argument("--limit", type=int, default=50)
    schedule_list.set_defaults(handler=_scheduler_list)
    run_due = schedule_actions.add_parser("run-due", help="Dispatch due continuations; call from an OS scheduler for background timing")
    run_due.add_argument("--limit", type=int, default=10)
    run_due.add_argument("--approve-cloud", action="store_true", help="Explicitly approve online mission context for this dispatch")
    run_due.add_argument("--allow-web", action="store_true", help="Explicitly allow public web research for this dispatch")
    run_due.set_defaults(handler=_scheduler_run_due)
    schedule_cancel = schedule_actions.add_parser("cancel", help="Cancel one pending continuation")
    schedule_cancel.add_argument("schedule_id")
    schedule_cancel.set_defaults(handler=_scheduler_cancel)

    resume = sub.add_parser("resume", help="Continue a saved mission")
    resume.add_argument("mission_id")
    resume.add_argument("instruction", nargs="*")
    resume.add_argument("--approve-cloud", action="store_true", help="Approve sending this continuation and mission context to an online provider")
    resume.add_argument("--allow-web", action="store_true", help="Allow this continuation to send search queries and public HTTPS URLs to web hosts")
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
    print(f"Default: {settings.default_provider}")
    for name, provider in settings.providers.items():
        print(f"{name:14} {provider.locality:6} {provider.adapter:20} model={provider.model or '(not set)'}")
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


def _run(args: argparse.Namespace) -> int:
    settings = _settings(args)
    provider_name = args.provider or settings.default_provider
    provider_settings = settings.providers.get(provider_name)
    if provider_settings is None:
        raise ValueError(f"Provider {provider_name!r} is not configured. Choose one of: {', '.join(settings.providers)}")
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
        "events_returned": len(events),
        "events_limit": max(1, min(int(args.events), 500)),
    }, ensure_ascii=False, indent=2))
    return 0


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
    if args.allow_web:
        print("Web research enabled for this dispatch: minimized queries and requested public HTTPS URLs may be sent to public web hosts.")
    with StateStore(settings.database_path) as store:
        due_schedules = store.list_due_mission_schedules(limit=args.limit)
        if not due_schedules:
            print("No due scheduled continuations.")
            return 0
        for item in due_schedules:
            mission = store.load_mission(item["mission_id"])
            if not mission:
                print(f"{item['id']}: mission was deleted; skipping.")
                continue
            provider_name = mission["provider"]
            provider_settings = settings.providers.get(provider_name)
            if not provider_settings:
                print(f"{item['id']}: provider {provider_name!r} is not configured; leaving pending.")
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
    print(f"Processed {processed} due scheduled continuation(s).")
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
        if provider_settings.locality == "online" and not args.approve_cloud:
            raise PrivacyError("Resuming this mission sends its prior context and continuation to an online provider. Rerun with --approve-cloud.")
        if provider_settings.locality == "online":
            host = urlparse(provider_settings.base_url).hostname or provider_settings.base_url
            print(f"Online-profile approval active: this mission context may be relayed by {provider_name} (endpoint: {host}).")
        if args.allow_web:
            print("Web research enabled: minimized queries and requested public HTTPS URLs go to public web hosts; web tools do not send local files or desktop state.")
        runner = MissionRunner(settings, store, provider_name, provider_settings, _approval_prompt)
        result = runner.resume(
            args.mission_id,
            " ".join(args.instruction).strip() or None,
            approve_cloud_prompt=args.approve_cloud,
            allow_web=args.allow_web,
        )
    _print_result(result)
    return 0 if result.status == "completed" else 1


def _approval_prompt(tool: Tool, arguments: dict[str, Any]) -> bool:
    print("\nJarvis requests approval for a computer-changing action:")
    print(f"  Tool: {tool.name}")
    print("  Arguments: " + json.dumps(arguments, ensure_ascii=False, indent=2)[:5000])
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
