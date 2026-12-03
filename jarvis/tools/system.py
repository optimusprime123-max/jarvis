from __future__ import annotations

import os
import subprocess
import threading
from pathlib import Path
from typing import Any

from jarvis.tools.files import resolve_granted_path
from jarvis.tools.registry import Tool, ToolContext, ToolRegistry


MAX_COMMAND_OUTPUT_BYTES = 30_000


def install_system_tools(registry: ToolRegistry) -> None:
    registry.add(Tool(
        name="system.run_command",
        description=(
            "Run one local executable with explicit argument strings, from a folder inside a Jarvis-granted root. "
            "There is no implicit shell expansion. The result marks nonzero exit codes and timeouts as failures. "
            "This is powerful and always asks the user to approve the exact command."
        ),
        parameters={
            "type": "object",
            "properties": {
                "executable": {"type": "string", "minLength": 1, "maxLength": 2048},
                "arguments": {"type": "array", "maxItems": 80, "items": {"type": "string", "maxLength": 8000}},
                "cwd": {"type": "string", "minLength": 1, "maxLength": 4096},
                "timeout_seconds": {"type": "integer"},
            },
            "required": ["executable", "arguments", "cwd"],
            "additionalProperties": False,
        },
        sensitivity="local_execution",
        execute=_run_command,
        approval_required=True,
    ))


def _run_command(args: dict[str, Any], context: ToolContext) -> dict[str, Any]:
    executable = args["executable"]
    cwd = resolve_granted_path(args["cwd"], context.settings.allowed_roots, excluded_directories=context.settings.excluded_directories)
    if not cwd.is_dir():
        raise NotADirectoryError(cwd)
    timeout = max(1, min(int(args.get("timeout_seconds", 60)), 180))
    argv = [executable, *args["arguments"]]
    env = _minimal_environment()
    process = subprocess.Popen(
        argv,
        cwd=cwd,
        env=env,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.STDOUT,
        shell=False,
        creationflags=subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0,
    )
    captured = bytearray()
    capture_lock = threading.Lock()
    truncated = [False]

    def drain_output() -> None:
        assert process.stdout is not None
        try:
            while True:
                chunk = process.stdout.read1(8192)
                if not chunk:
                    return
                with capture_lock:
                    remaining = MAX_COMMAND_OUTPUT_BYTES - len(captured)
                    if remaining > 0:
                        captured.extend(chunk[:remaining])
                    if len(chunk) > max(remaining, 0):
                        truncated[0] = True
        except (OSError, ValueError):
            # The parent can close the pipe if a child process outlives the command timeout.
            return

    reader = threading.Thread(target=drain_output, name="JarvisCommandOutput", daemon=True)
    reader.start()
    timed_out = False
    try:
        return_code = process.wait(timeout=timeout)
    except subprocess.TimeoutExpired:
        timed_out = True
        try:
            process.kill()
        except OSError:
            pass
        process.wait()
        return_code = process.returncode
    reader.join(timeout=2)
    if process.stdout is not None:
        try:
            process.stdout.close()
        except (OSError, ValueError):
            pass
    if reader.is_alive():
        reader.join(timeout=1)
    with capture_lock:
        output_bytes = bytes(captured)
        was_truncated = truncated[0]
    output = output_bytes.decode("utf-8", errors="replace")
    if was_truncated:
        output += "\n[OUTPUT TRUNCATED BY JARVIS]"
    failure_kind = "timeout" if timed_out else "nonzero_exit" if return_code != 0 else None
    return {
        "success": failure_kind is None,
        "failure_kind": failure_kind,
        "return_code": return_code,
        "output": output,
        "timed_out": timed_out,
    }


def _minimal_environment() -> dict[str, str]:
    names = (
        ("PATH", "SystemRoot", "WINDIR", "TEMP", "TMP", "USERPROFILE", "LOCALAPPDATA", "APPDATA", "HOMEDRIVE", "HOMEPATH", "PATHEXT", "COMSPEC", "PROGRAMFILES", "PROGRAMFILES(X86)")
        if os.name == "nt"
        else ("PATH", "HOME", "TMPDIR", "LANG", "LC_ALL", "DISPLAY", "WAYLAND_DISPLAY")
    )
    return {name: os.environ[name] for name in names if os.environ.get(name)}
