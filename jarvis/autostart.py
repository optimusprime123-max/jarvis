from __future__ import annotations

import csv
import io
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from dataclasses import dataclass
from pathlib import Path


TASK_NAME = "Jarvis Local Mission Watcher"
OWNERSHIP_MARKER = "jarvis-local:scheduler-watch:v1"
_TASK_NAMESPACE = "http://schemas.microsoft.com/windows/2004/02/mit/task"


class AutoStartError(RuntimeError):
    """Raised when the Windows logon task cannot be safely managed."""


@dataclass(frozen=True)
class AutoStartStatus:
    exists: bool
    managed_by_jarvis: bool


def build_task_xml(
    config_path: Path,
    data_dir: Path,
    executable: str,
    user_sid: str,
) -> bytes:
    """Build an interactive, least-privilege, current-user logon task."""
    if not re.fullmatch(r"S-\d-(?:\d+-)*\d+", user_sid):
        raise ValueError("Current Windows user SID is invalid.")

    namespace = f"{{{_TASK_NAMESPACE}}}"
    ET.register_namespace("", _TASK_NAMESPACE)
    task = ET.Element(namespace + "Task", {"version": "1.2"})
    registration = ET.SubElement(task, namespace + "RegistrationInfo")
    ET.SubElement(registration, namespace + "Author").text = "Jarvis local"
    ET.SubElement(registration, namespace + "Description").text = (
        f"Local-only Jarvis scheduler watcher ({OWNERSHIP_MARKER}; user_sid={user_sid})."
    )

    triggers = ET.SubElement(task, namespace + "Triggers")
    logon = ET.SubElement(triggers, namespace + "LogonTrigger")
    ET.SubElement(logon, namespace + "Enabled").text = "true"
    ET.SubElement(logon, namespace + "UserId").text = user_sid

    principals = ET.SubElement(task, namespace + "Principals")
    principal = ET.SubElement(principals, namespace + "Principal", {"id": "Author"})
    ET.SubElement(principal, namespace + "UserId").text = user_sid
    ET.SubElement(principal, namespace + "LogonType").text = "InteractiveToken"
    ET.SubElement(principal, namespace + "RunLevel").text = "LeastPrivilege"

    settings = ET.SubElement(task, namespace + "Settings")
    values = {
        "MultipleInstancesPolicy": "IgnoreNew",
        "DisallowStartIfOnBatteries": "false",
        "StopIfGoingOnBatteries": "false",
        "AllowHardTerminate": "true",
        "StartWhenAvailable": "true",
        "Enabled": "true",
        "Hidden": "false",
        "RunOnlyIfIdle": "false",
        "WakeToRun": "false",
        "ExecutionTimeLimit": "PT0S",
        "Priority": "7",
    }
    for key, value in values.items():
        ET.SubElement(settings, namespace + key).text = value

    actions = ET.SubElement(task, namespace + "Actions", {"Context": "Author"})
    action = ET.SubElement(actions, namespace + "Exec")
    ET.SubElement(action, namespace + "Command").text = str(Path(executable).absolute())
    command_line = subprocess.list2cmdline(
        [
            "-m",
            "jarvis",
            "--config",
            str(config_path.resolve()),
            "scheduler",
            "watch",
        ]
    )
    ET.SubElement(action, namespace + "Arguments").text = command_line
    ET.SubElement(action, namespace + "WorkingDirectory").text = str(Path(__file__).resolve().parent.parent)
    return ET.tostring(task, encoding="utf-16", xml_declaration=True)


def inspect_autostart() -> AutoStartStatus:
    _require_windows()
    task_xml = _read_task_xml()
    if task_xml is None:
        return AutoStartStatus(exists=False, managed_by_jarvis=False)
    return AutoStartStatus(exists=True, managed_by_jarvis=_has_ownership_marker(task_xml))


def install_autostart(config_path: Path, data_dir: Path) -> None:
    _require_windows()
    config_path = config_path.expanduser().resolve()
    data_dir = data_dir.expanduser().resolve()
    if not config_path.is_file():
        raise AutoStartError(f"Jarvis config does not exist: {config_path}")
    if not data_dir.is_dir():
        raise AutoStartError(f"Jarvis data directory does not exist: {data_dir}")

    existing = inspect_autostart()
    if existing.exists and not existing.managed_by_jarvis:
        raise AutoStartError(
            f"Task name {TASK_NAME!r} is already used by another task; it was left unchanged."
        )

    executable = Path(sys.executable).absolute()
    user_sid = _current_user_sid()
    task_xml = build_task_xml(config_path, data_dir, str(executable), user_sid)
    with tempfile.TemporaryDirectory(prefix="jarvis-task-") as temp_dir:
        xml_path = Path(temp_dir) / "watcher.xml"
        xml_path.write_bytes(task_xml)
        result = _run_schtasks(["/Create", "/TN", TASK_NAME, "/XML", str(xml_path), "/F"])
    if result.returncode != 0:
        raise AutoStartError(_format_failure("install the logon task", result))


def remove_autostart() -> bool:
    _require_windows()
    existing = inspect_autostart()
    if not existing.exists:
        return False
    if not existing.managed_by_jarvis:
        raise AutoStartError(
            f"Task name {TASK_NAME!r} belongs to another task; it was left unchanged."
        )
    result = _run_schtasks(["/Delete", "/TN", TASK_NAME, "/F"])
    if result.returncode != 0:
        raise AutoStartError(_format_failure("remove the logon task", result))
    return True


def _read_task_xml() -> str | None:
    listing = _run_schtasks(["/Query", "/FO", "CSV", "/NH"])
    if listing.returncode != 0:
        raise AutoStartError(_format_failure("inspect scheduled tasks", listing))

    task_path = "\\" + TASK_NAME
    try:
        exists = any(
            row and row[0].strip().casefold() == task_path.casefold()
            for row in csv.reader(io.StringIO(listing.stdout))
        )
    except csv.Error as exc:
        raise AutoStartError("Windows returned an unreadable scheduled-task list.") from exc
    if not exists:
        return None

    result = _run_schtasks(["/Query", "/TN", TASK_NAME, "/XML"])
    if result.returncode != 0:
        raise AutoStartError(_format_failure("inspect the Jarvis task", result))
    return result.stdout


def _has_ownership_marker(task_xml: str) -> bool:
    try:
        root = ET.fromstring(task_xml)
    except ET.ParseError as exc:
        raise AutoStartError("The existing task XML is malformed; it was left unchanged.") from exc
    description = root.find(f".//{{{_TASK_NAMESPACE}}}Description")
    if description is None or not description.text or OWNERSHIP_MARKER not in description.text:
        return False
    match = re.search(r"(?:^|;)\s*user_sid=([A-Za-z0-9-]+)", description.text)
    principal = root.find(f".//{{{_TASK_NAMESPACE}}}Principal/{{{_TASK_NAMESPACE}}}UserId")
    if match is None or principal is None or not principal.text:
        return False
    current_sid = _current_user_sid()
    return match.group(1) == current_sid and principal.text.strip() == current_sid


def _current_user_sid() -> str:
    whoami = shutil.which("whoami.exe") or shutil.which("whoami")
    if not whoami:
        raise AutoStartError("whoami.exe was not found; cannot bind the task to the current Windows user.")
    result = subprocess.run(
        [whoami, "/user", "/fo", "csv", "/nh"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if result.returncode != 0:
        raise AutoStartError(_format_failure("identify the current Windows user", result))
    try:
        rows = list(csv.reader(io.StringIO(result.stdout)))
        sid = rows[0][-1].strip() if rows and rows[0] else ""
    except (csv.Error, IndexError) as exc:
        raise AutoStartError("Windows returned an unreadable current-user identity.") from exc
    if not re.fullmatch(r"S-\d-(?:\d+-)*\d+", sid):
        raise AutoStartError("Windows returned an invalid current-user SID.")
    return sid


def _run_schtasks(arguments: list[str]) -> subprocess.CompletedProcess[str]:
    schtasks = shutil.which("schtasks.exe") or shutil.which("schtasks")
    if not schtasks:
        raise AutoStartError("schtasks.exe was not found; Windows Task Scheduler is unavailable.")
    return subprocess.run(
        [schtasks, *arguments],
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )


def _format_failure(action: str, result: subprocess.CompletedProcess[str]) -> str:
    detail = (result.stderr or result.stdout or "no details returned by Windows").strip()
    return f"Could not {action}: {detail[:500]}"


def _require_windows() -> None:
    if platform.system() != "Windows":
        raise AutoStartError("Windows logon auto-start is available only on Windows.")
