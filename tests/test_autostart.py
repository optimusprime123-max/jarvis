from __future__ import annotations

import subprocess
import tempfile
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path
from unittest.mock import patch

from jarvis.autostart import (
    AutoStartError,
    OWNERSHIP_MARKER,
    TASK_NAME,
    _has_ownership_marker,
    build_task_xml,
    inspect_autostart,
    install_autostart,
    remove_autostart,
)


USER_SID = "S-1-5-21-111111111-222222222-333333333-1001"
NAMESPACE = "{http://schemas.microsoft.com/windows/2004/02/mit/task}"


def completed(args: list[str], stdout: str = "", returncode: int = 0, stderr: str = "") -> subprocess.CompletedProcess[str]:
    return subprocess.CompletedProcess(args, returncode, stdout=stdout, stderr=stderr)


class AutoStartTests(unittest.TestCase):
    def test_task_xml_is_interactive_local_only_and_least_privilege(self) -> None:
        with tempfile.TemporaryDirectory() as temporary:
            base = Path(temporary)
            config = base / "Jarvis Data" / "config.json"
            data = config.parent
            xml = build_task_xml(config, data, r"C:\Python\python.exe", USER_SID)

        root = ET.fromstring(xml)
        self.assertEqual(root.findtext(f"{NAMESPACE}Principals/{NAMESPACE}Principal/{NAMESPACE}LogonType"), "InteractiveToken")
        self.assertEqual(root.findtext(f"{NAMESPACE}Principals/{NAMESPACE}Principal/{NAMESPACE}RunLevel"), "LeastPrivilege")
        self.assertEqual(root.findtext(f"{NAMESPACE}Principals/{NAMESPACE}Principal/{NAMESPACE}UserId"), USER_SID)
        self.assertEqual(root.findtext(f"{NAMESPACE}Triggers/{NAMESPACE}LogonTrigger/{NAMESPACE}UserId"), USER_SID)
        self.assertEqual(root.findtext(f"{NAMESPACE}Settings/{NAMESPACE}MultipleInstancesPolicy"), "IgnoreNew")
        self.assertEqual(root.findtext(f"{NAMESPACE}Settings/{NAMESPACE}ExecutionTimeLimit"), "PT0S")
        self.assertIn(OWNERSHIP_MARKER, root.findtext(f"{NAMESPACE}RegistrationInfo/{NAMESPACE}Description") or "")

        arguments = root.findtext(f"{NAMESPACE}Actions/{NAMESPACE}Exec/{NAMESPACE}Arguments") or ""
        self.assertIn("-m jarvis", arguments)
        self.assertIn("scheduler watch", arguments)
        self.assertNotIn("--approve-cloud", arguments)
        self.assertNotIn("--allow-web", arguments)
        self.assertNotIn("--use-memory", arguments)
        self.assertNotIn("--share-memory", arguments)
        self.assertIsNone(root.find(f".//{NAMESPACE}Password"))
        self.assertEqual(
            root.findtext(f"{NAMESPACE}Actions/{NAMESPACE}Exec/{NAMESPACE}WorkingDirectory"),
            str(Path(__file__).resolve().parent.parent),
        )

    def test_owned_task_for_another_windows_user_is_not_managed(self) -> None:
        other_sid = "S-1-5-21-999999999-888888888-777777777-1002"
        xml = build_task_xml(Path("C:/Jarvis/config.json"), Path("C:/Jarvis"), r"C:\Python\python.exe", other_sid)
        with patch("jarvis.autostart._current_user_sid", return_value=USER_SID):
            self.assertFalse(_has_ownership_marker(xml.decode("utf-16")))

    def test_install_status_and_remove_manage_only_the_owned_task(self) -> None:
        state: dict[str, str | None] = {"xml": None}
        calls: list[list[str]] = []

        def fake_schtasks(arguments: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(arguments)
            if arguments[:3] == ["/Query", "/FO", "CSV"]:
                if state["xml"] is None:
                    return completed(arguments)
                return completed(arguments, f'"\\{TASK_NAME}","N/A","Ready"\n')
            if arguments[:2] == ["/Query", "/TN"]:
                return completed(arguments, state["xml"] or "", returncode=0 if state["xml"] else 1)
            if arguments[0] == "/Create":
                xml_path = Path(arguments[4])
                state["xml"] = xml_path.read_bytes().decode("utf-16")
                return completed(arguments, "SUCCESS: The scheduled task was created.")
            if arguments[0] == "/Delete":
                state["xml"] = None
                return completed(arguments, "SUCCESS: The scheduled task was deleted.")
            self.fail(f"Unexpected schtasks command: {arguments}")

        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary) / "Jarvis Data"
            data.mkdir()
            config = data / "config.json"
            config.write_text("{}", encoding="utf-8")
            with (
                patch("jarvis.autostart.platform.system", return_value="Windows"),
                patch("jarvis.autostart._current_user_sid", return_value=USER_SID),
                patch("jarvis.autostart.shutil.which", return_value="schtasks.exe"),
                patch("jarvis.autostart._run_schtasks", side_effect=fake_schtasks),
            ):
                install_autostart(config, data)
                self.assertTrue(inspect_autostart().managed_by_jarvis)
                self.assertTrue(remove_autostart())
                self.assertFalse(inspect_autostart().exists)

        self.assertIsNone(state["xml"])
        create_calls = [call for call in calls if call[0] == "/Create"]
        self.assertEqual(len(create_calls), 1)
        self.assertNotIn("/Run", [argument for call in calls for argument in call])

    def test_existing_unowned_task_is_never_replaced_or_removed(self) -> None:
        unrelated_xml = (
            f'<Task xmlns="{NAMESPACE[1:-1]}"><RegistrationInfo>'
            "<Description>Another application task</Description>"
            "</RegistrationInfo></Task>"
        )
        calls: list[list[str]] = []

        def fake_schtasks(arguments: list[str]) -> subprocess.CompletedProcess[str]:
            calls.append(arguments)
            if arguments[:3] == ["/Query", "/FO", "CSV"]:
                return completed(arguments, f'"\\{TASK_NAME}","N/A","Ready"\n')
            if arguments[:2] == ["/Query", "/TN"]:
                return completed(arguments, unrelated_xml)
            self.fail(f"Unowned tasks must not be changed: {arguments}")

        with tempfile.TemporaryDirectory() as temporary:
            data = Path(temporary)
            config = data / "config.json"
            config.write_text("{}", encoding="utf-8")
            with (
                patch("jarvis.autostart.platform.system", return_value="Windows"),
                patch("jarvis.autostart.shutil.which", return_value="schtasks.exe"),
                patch("jarvis.autostart._run_schtasks", side_effect=fake_schtasks),
            ):
                status = inspect_autostart()
                self.assertTrue(status.exists)
                self.assertFalse(status.managed_by_jarvis)
                with self.assertRaises(AutoStartError):
                    install_autostart(config, data)
                with self.assertRaises(AutoStartError):
                    remove_autostart()

        self.assertFalse(any(call[0] in {"/Create", "/Delete"} for call in calls))

    def test_autostart_controls_reject_non_windows_platforms(self) -> None:
        with patch("jarvis.autostart.platform.system", return_value="Linux"):
            with self.assertRaisesRegex(AutoStartError, "only on Windows"):
                inspect_autostart()


if __name__ == "__main__":
    unittest.main()
