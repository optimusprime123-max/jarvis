from __future__ import annotations

import os
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import Mock, patch

from jarvis.agent import MissionResult
from jarvis.config import ProviderSettings, Settings
from jarvis.folder_watches import (
    FolderWatchError,
    capture_folder_snapshot,
    diff_folder_snapshots,
    process_due_folder_watches,
    validate_watch_folder,
)
from jarvis.storage import StateStore, StorageError


def make_settings(data_dir: Path, root: Path, *, locality: str = "local") -> Settings:
    data_dir.mkdir(parents=True, exist_ok=True)
    provider = ProviderSettings("fake", locality, "http://127.0.0.1", "fake-model", "", context_window_tokens=8192)
    return Settings(
        data_dir=data_dir,
        config_file=data_dir / "config.json",
        allowed_roots=(root,),
        skills_roots=(),
        excluded_directories=("node_modules", "__pycache__"),
        max_index_file_bytes=2_000_000,
        max_read_bytes=1_000_000,
        max_tool_rounds=8,
        providers={"local": provider},
        default_provider="local",
    )


class FolderSnapshotTests(unittest.TestCase):
    def test_snapshot_detects_add_modify_delete_and_ignores_nested_entries(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "same.txt").write_text("a", encoding="utf-8")
            nested = folder / "nested"
            nested.mkdir()
            (nested / "ignored.txt").write_text("not part of the direct-entry scan", encoding="utf-8")
            before = capture_folder_snapshot(folder)
            (folder / "same.txt").write_text("changed and longer", encoding="utf-8")
            (folder / "new.md").write_text("new", encoding="utf-8")
            (folder / "gone.txt").write_text("temporary", encoding="utf-8")
            prior_to_delete = capture_folder_snapshot(folder)
            (folder / "gone.txt").unlink()
            after = capture_folder_snapshot(folder)

            self.assertEqual(
                diff_folder_snapshots(before, after),
                [{"path": "new.md", "kind": "added"}, {"path": "same.txt", "kind": "modified"}],
            )
            self.assertEqual(diff_folder_snapshots(prior_to_delete, after), [{"path": "gone.txt", "kind": "deleted"}])
            self.assertNotIn("nested/ignored.txt", after["files"])

    def test_snapshot_refuses_to_advance_beyond_file_limit(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "a.txt").write_text("a", encoding="utf-8")
            (folder / "b.txt").write_text("b", encoding="utf-8")
            with self.assertRaises(FolderWatchError):
                capture_folder_snapshot(folder, maximum_files=1)

    def test_snapshot_bounds_directory_entries_even_when_they_are_not_files(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            folder = Path(temp)
            (folder / "first").mkdir()
            (folder / "second").mkdir()
            with patch("jarvis.folder_watches.MAX_WATCHED_ENTRIES", 1):
                with self.assertRaises(FolderWatchError):
                    capture_folder_snapshot(folder)

    def test_folder_must_be_within_granted_root(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            granted = base / "granted"
            outside = base / "outside"
            granted.mkdir()
            outside.mkdir()
            settings = make_settings(base / "state", granted)
            self.assertEqual(validate_watch_folder(granted, settings), granted.resolve())
            with self.assertRaises(FolderWatchError):
                validate_watch_folder(outside, settings)


class FolderWatchStorageTests(unittest.TestCase):
    def test_claims_are_exclusive_changes_coalesce_and_remain_durable(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "watched"
            folder.mkdir()
            database = base / "jarvis.sqlite3"
            snapshot = {"version": 1, "files": {"base.txt": {"size_bytes": 1, "modified_ns": 10}}}
            with StateStore(database) as store:
                watch = store.create_folder_watch(str(folder), "local", "review changed files", 60, snapshot)
                mission_id = store.create_mission("local review", "local", {"locality": "local"}, [])
                store._db.execute("UPDATE folder_watches SET next_scan_at='2000-01-01T00:00:00+00:00' WHERE id=?", (watch["id"],))
                first_claim = store.claim_due_folder_watches()
                self.assertEqual(len(first_claim), 1)
                self.assertEqual(store.claim_due_folder_watches(), [])
                token = first_claim[0]["claim_token"]
                current = {"version": 1, "files": {"base.txt": {"size_bytes": 4, "modified_ns": 20}}}
                batch = store.save_folder_watch_scan(
                    watch["id"], token, current, [{"path": "new.txt", "kind": "added"}],
                    (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                )
                self.assertEqual([item["kind"] for item in batch["changes"]], ["added"])
                current2 = {"version": 1, "files": {"base.txt": {"size_bytes": 4, "modified_ns": 20}}}
                batch2 = store.save_folder_watch_scan(
                    watch["id"], token, current2,
                    [{"path": "new.txt", "kind": "modified"}, {"path": "second.txt", "kind": "added"}],
                    (datetime.now(timezone.utc) + timedelta(hours=1)).isoformat(),
                )
                self.assertEqual(batch2["changes"], [
                    {"path": "new.txt", "kind": "added"}, {"path": "second.txt", "kind": "added"}
                ])
                self.assertTrue(store.finish_folder_watch(watch["id"], token, error="temporary local model failure"))

                reopened = StateStore(database)
                try:
                    retry = reopened.claim_due_folder_watches(
                        now=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
                    )
                    self.assertEqual(len(retry), 1)
                    self.assertEqual(retry[0]["pending"]["changes"], batch2["changes"])
                    self.assertTrue(reopened.finish_folder_watch(watch["id"], retry[0]["claim_token"], mission_id=mission_id))
                    final = reopened.list_folder_watches()[0]
                    self.assertEqual(final["last_mission_id"], mission_id)
                    self.assertIsNone(reopened._db.execute("SELECT pending_changes FROM folder_watches WHERE id=?", (watch["id"],)).fetchone()[0])
                finally:
                    reopened.close()

    def test_pausing_and_removing_controls_watch_lifecycle(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "watched"
            folder.mkdir()
            with StateStore(base / "state.sqlite3") as store:
                watch = store.create_folder_watch(str(folder), "local", "review", 120, capture_folder_snapshot(folder))
                with self.assertRaises(StorageError):
                    store.create_folder_watch(str(folder), "local", "duplicate", 120, capture_folder_snapshot(folder))
                self.assertTrue(store.set_folder_watch_status(watch["id"], "paused"))
                self.assertEqual(store.list_folder_watches()[0]["status"], "paused")
                self.assertTrue(store.set_folder_watch_status(watch["id"], "active"))
                self.assertEqual(store.list_folder_watches()[0]["status"], "active")
                self.assertTrue(store.delete_folder_watch(watch["id"]))
                self.assertEqual(store.list_folder_watches(), [])

    def test_repeated_failures_pause_trigger_and_resume_resets_failures(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "watched"
            folder.mkdir()
            snapshot = capture_folder_snapshot(folder)
            with StateStore(base / "state.sqlite3") as store:
                watch = store.create_folder_watch(str(folder), "local", "review", 60, snapshot)
                store._db.execute("UPDATE folder_watches SET next_scan_at='2000-01-01T00:00:00+00:00' WHERE id=?", (watch["id"],))
                for attempt in range(5):
                    claim = store.claim_due_folder_watches(
                        now=(datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat()
                    )[0]
                    current = {"version": 1, "files": {"changed.txt": {"size_bytes": 1, "modified_ns": 10}}}
                    changes = [{"path": "changed.txt", "kind": "added"}] if attempt == 0 else []
                    store.save_folder_watch_scan(
                        watch["id"], claim["claim_token"], current, changes,
                        (datetime.now(timezone.utc) + timedelta(minutes=2)).isoformat(),
                    )
                    store.finish_folder_watch(watch["id"], claim["claim_token"], error=f"failure {attempt + 1}")
                if attempt == 0:
                    self.assertEqual(store.claim_due_folder_watches(), [])
                paused = store.list_folder_watches()[0]
                self.assertEqual(paused["status"], "paused")
                self.assertEqual(paused["attempts"], 5)
                self.assertEqual(store.claim_due_folder_watches(), [])
                store.set_folder_watch_status(watch["id"], "active")
                resumed = store.list_folder_watches()[0]
                self.assertEqual(resumed["attempts"], 0)
                self.assertEqual(len(store.claim_due_folder_watches()), 1)


class FolderWatchRunnerTests(unittest.TestCase):
    def test_due_change_uses_scoped_read_only_local_registry(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "watched"
            folder.mkdir()
            (folder / "before.txt").write_text("before", encoding="utf-8")
            settings = make_settings(base / "data", folder)
            with StateStore(settings.database_path) as store:
                initial = capture_folder_snapshot(folder)
                watch = store.create_folder_watch(str(folder), "local", "review incoming notes", 60, initial)
                store._db.execute("UPDATE folder_watches SET next_scan_at='2000-01-01T00:00:00+00:00' WHERE id=?", (watch["id"],))
                (folder / "new.txt").write_text("new private content", encoding="utf-8")
                mission_id = store.create_mission("fake result", "local", {"locality": "local"}, [])
                runner = Mock()
                runner.start.return_value = MissionResult(mission_id, "No follow-up needed.", "completed", 1, 0, 0.1)
                with patch("jarvis.folder_watches.MissionRunner", return_value=runner) as runner_type:
                    outcomes = process_due_folder_watches(settings, store)

                self.assertEqual(outcomes[0]["status"], "reviewed")
                constructed_settings = runner_type.call_args.args[0]
                self.assertEqual(constructed_settings.allowed_roots, (folder,))
                registry = runner_type.call_args.kwargs["registry"]
                self.assertEqual(registry.names(), ("files.list", "files.read"))
                self.assertEqual(runner.start.call_args.args[0] and runner.start.call_args.args[0].count("new.txt"), 1)
                self.assertEqual(store.list_folder_watches()[0]["last_mission_id"], mission_id)

    def test_provider_that_is_now_online_is_never_invoked(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            folder = base / "watched"
            folder.mkdir()
            settings = make_settings(base / "data", folder, locality="online")
            with StateStore(settings.database_path) as store:
                watch = store.create_folder_watch(str(folder), "local", "review", 60, capture_folder_snapshot(folder))
                store._db.execute("UPDATE folder_watches SET next_scan_at='2000-01-01T00:00:00+00:00' WHERE id=?", (watch["id"],))
                (folder / "changed.txt").write_text("local content", encoding="utf-8")
                with patch("jarvis.folder_watches.MissionRunner") as runner_type:
                    outcomes = process_due_folder_watches(settings, store)
                runner_type.assert_not_called()
                self.assertEqual(outcomes[0]["status"], "failed")
                self.assertEqual(store.list_folder_watches()[0]["attempts"], 1)


if __name__ == "__main__":
    unittest.main()
