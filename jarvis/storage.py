from __future__ import annotations

import ctypes
import errno
import hashlib
import json
import os
import re
import sqlite3
import stat
import threading
import zlib
from ctypes import wintypes
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any
from uuid import uuid4


SCHEMA_VERSION = 11
MAX_RESEARCH_SOURCES_PER_MISSION = 100
MAX_RESEARCH_SOURCE_TEXT_CHARS = 32_000
MAX_USER_MEMORIES = 500
MAX_USER_MEMORY_CONTENT_CHARS = 4_000
MAX_USER_MEMORY_TAGS = 8
MAX_FOLDER_WATCH_FILES = 5_000
_USER_MEMORY_SECRET_RE = re.compile(
    r"(?i)(-----BEGIN [A-Z ]*PRIVATE KEY-----|"
    r"\b(?:api[_ -]?key|access[_ -]?token|auth(?:orization)?|credential|client[_ -]?secret|cookie|"
    r"password|passwd|secret|session|token|private[_ -]?key|refresh[_ -]?token|"
    r"(?:one[_ -]?time|verification|security)[_ -]?code|otp)\s*['\"]?\s*[:=]\s*['\"]?[^\s,;]+|"
    r"\b(?:gh[pousr]_[A-Za-z0-9]{20,}|sk-[A-Za-z0-9]{16,}|sk_(?:live|test)_[A-Za-z0-9]{16,}|"
    r"AKIA[0-9A-Z]{16}|AIza[0-9A-Za-z_-]{30,})\b|"
    r"\bBearer\s+[A-Za-z0-9._~+/-]{16,})"
)


class StorageError(RuntimeError):
    pass


class MissionRunBusyError(StorageError):
    pass


class ModelBudgetExceeded(StorageError):
    """A mission cannot make another provider request within its configured allowance."""


_PROCESS_MISSION_LOCKS: set[str] = set()
_PROCESS_MISSION_LOCKS_GUARD = threading.Lock()


class _MissionRunLock:
    def __init__(self, key: str, file_descriptor: int):
        self._key = key
        self._file_descriptor: int | None = file_descriptor

    def release(self) -> None:
        file_descriptor = self._file_descriptor
        if file_descriptor is None:
            return
        self._file_descriptor = None
        try:
            os.lseek(file_descriptor, 0, os.SEEK_SET)
            if os.name == "nt":
                import msvcrt

                msvcrt.locking(file_descriptor, msvcrt.LK_UNLCK, 1)
            else:
                import fcntl

                fcntl.flock(file_descriptor, fcntl.LOCK_UN)
        except OSError:
            # Closing the descriptor still releases the operating-system lock.
            pass
        finally:
            try:
                os.close(file_descriptor)
            finally:
                with _PROCESS_MISSION_LOCKS_GUARD:
                    _PROCESS_MISSION_LOCKS.discard(self._key)

    def __enter__(self) -> "_MissionRunLock":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.release()


class LocalCipher:
    """Protects mission text with Windows DPAPI; payloads never leave the user profile."""

    _PREFIX = b"JARVIS-DPAPI-1\x00"

    def protect(self, value: bytes) -> bytes:
        if os.name != "nt":
            return b"JARVIS-LOCAL-1\x00" + value
        input_blob, input_buffer = _data_blob(value)
        output_blob = _DATA_BLOB()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ok = crypt32.CryptProtectData(
            ctypes.byref(input_blob), None, None, None, None, 0x01, ctypes.byref(output_blob)
        )
        _ = input_buffer
        if not ok:
            raise OSError(ctypes.get_last_error(), "Windows DPAPI could not protect local mission data")
        try:
            return self._PREFIX + ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            kernel32.LocalFree(output_blob.pbData)

    def unprotect(self, value: bytes) -> bytes:
        if value.startswith(b"JARVIS-LOCAL-1\x00"):
            return value[len(b"JARVIS-LOCAL-1\x00") :]
        if not value.startswith(self._PREFIX) or os.name != "nt":
            raise StorageError("Mission data was encrypted on a different machine or is unreadable.")
        encrypted = value[len(self._PREFIX) :]
        input_blob, input_buffer = _data_blob(encrypted)
        output_blob = _DATA_BLOB()
        crypt32 = ctypes.WinDLL("crypt32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(input_blob), None, None, None, None, 0x01, ctypes.byref(output_blob)
        )
        _ = input_buffer
        if not ok:
            raise OSError(ctypes.get_last_error(), "Windows DPAPI could not decrypt local mission data")
        try:
            return ctypes.string_at(output_blob.pbData, output_blob.cbData)
        finally:
            kernel32.LocalFree(output_blob.pbData)


class _DATA_BLOB(ctypes.Structure):
    _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_byte))]


def _data_blob(value: bytes) -> tuple[_DATA_BLOB, Any]:
    buffer = ctypes.create_string_buffer(value, len(value))
    pointer = ctypes.cast(buffer, ctypes.POINTER(ctypes.c_byte))
    return _DATA_BLOB(len(value), pointer), buffer


class StateStore:
    def __init__(self, database_path: Path):
        database_path = Path(database_path).resolve()
        self.database_path = database_path
        database_path.parent.mkdir(parents=True, exist_ok=True)
        if os.name != "nt":
            try:
                database_path.parent.chmod(0o700)
            except OSError:
                pass
        self._lock = threading.RLock()
        self._cipher = LocalCipher()
        self._db = sqlite3.connect(database_path, check_same_thread=False, timeout=5)
        self._db.row_factory = sqlite3.Row
        self._db.execute("PRAGMA journal_mode=WAL")
        self._db.execute("PRAGMA synchronous=NORMAL")
        self._db.execute("PRAGMA foreign_keys=ON")
        self._db.execute("PRAGMA busy_timeout=5000")
        self._db.execute("PRAGMA secure_delete=ON")
        try:
            self._create_schema()
        except Exception:
            self._db.close()
            raise
        if os.name != "nt":
            try:
                database_path.chmod(0o600)
            except OSError:
                pass

    def __enter__(self) -> "StateStore":
        return self

    def __exit__(self, _exc_type: Any, _exc: Any, _traceback: Any) -> None:
        self.close()

    def _create_schema(self) -> None:
        current_version = int(self._db.execute("PRAGMA user_version").fetchone()[0])
        if current_version > SCHEMA_VERSION:
            raise StorageError(
                f"Jarvis data uses schema version {current_version}, newer than this runtime supports ({SCHEMA_VERSION})."
            )
        with self._lock, self._db:
            self._db.executescript(
                """
                CREATE TABLE IF NOT EXISTS missions (
                    id TEXT PRIMARY KEY,
                    goal BLOB NOT NULL,
                    provider TEXT NOT NULL,
                    status TEXT NOT NULL,
                    messages BLOB NOT NULL,
                    privacy_json TEXT NOT NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE TABLE IF NOT EXISTS mission_events (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    created_at TEXT NOT NULL,
                    kind TEXT NOT NULL,
                    details BLOB NOT NULL
                );
                CREATE TABLE IF NOT EXISTS research_sources (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    retrieved_at TEXT NOT NULL,
                    content_sha256 TEXT NOT NULL,
                    payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS research_sources_mission_idx
                    ON research_sources(mission_id, id);
                CREATE TABLE IF NOT EXISTS user_memories (
                    id INTEGER PRIMARY KEY AUTOINCREMENT,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    revision INTEGER NOT NULL DEFAULT 1 CHECK(revision >= 1),
                    payload BLOB NOT NULL
                );
                CREATE INDEX IF NOT EXISTS user_memories_updated_idx
                    ON user_memories(updated_at DESC, id DESC);
                CREATE TABLE IF NOT EXISTS tool_effects (
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    actor TEXT NOT NULL,
                    call_id TEXT NOT NULL,
                    tool TEXT NOT NULL,
                    sensitivity TEXT NOT NULL,
                    arguments_sha256 TEXT NOT NULL CHECK(length(arguments_sha256) = 64),
                    status TEXT NOT NULL CHECK(status IN (
                        'pending_approval', 'approved', 'denied', 'running', 'completed',
                        'uncertain', 'invalidated', 'interrupted_before_decision', 'interrupted_before_effect'
                    )),
                    request_event_id INTEGER,
                    approval_event_id INTEGER,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(mission_id, actor, call_id)
                );
                CREATE INDEX IF NOT EXISTS tool_effects_mission_idx
                    ON tool_effects(mission_id, created_at DESC);
                CREATE TABLE IF NOT EXISTS mission_schedules (
                    id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    due_at TEXT NOT NULL,
                    instruction BLOB NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('pending', 'running', 'delivered', 'cancelled', 'failed')),
                    claim_token TEXT,
                    lease_until TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0,
                    result_status TEXT,
                    last_error BLOB,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mission_schedules_due_idx ON mission_schedules(status, due_at);
                CREATE UNIQUE INDEX IF NOT EXISTS mission_schedules_active_mission_idx
                    ON mission_schedules(mission_id) WHERE status IN ('pending', 'running');
                CREATE TABLE IF NOT EXISTS folder_watches (
                    id TEXT PRIMARY KEY,
                    source_mission_id TEXT REFERENCES missions(id) ON DELETE SET NULL,
                    status TEXT NOT NULL CHECK(status IN ('active', 'paused')),
                    config BLOB NOT NULL,
                    snapshot BLOB NOT NULL,
                    pending_changes BLOB,
                    pending_batch_id TEXT,
                    next_scan_at TEXT NOT NULL,
                    claim_token TEXT,
                    lease_until TEXT,
                    attempts INTEGER NOT NULL DEFAULT 0 CHECK(attempts >= 0),
                    last_error BLOB,
                    last_mission_id TEXT REFERENCES missions(id) ON DELETE SET NULL,
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS folder_watches_due_idx
                    ON folder_watches(status, next_scan_at);
                CREATE TABLE IF NOT EXISTS mission_model_calls (
                    id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    actor TEXT NOT NULL,
                    input_estimate INTEGER NOT NULL CHECK(input_estimate >= 0),
                    output_limit INTEGER NOT NULL CHECK(output_limit > 0),
                    reserved_tokens INTEGER NOT NULL CHECK(reserved_tokens > 0),
                    actual_tokens INTEGER,
                    usage_reported INTEGER NOT NULL DEFAULT 0 CHECK(usage_reported IN (0, 1)),
                    status TEXT NOT NULL CHECK(status IN ('reserved', 'settled')),
                    created_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS mission_model_calls_mission_idx
                    ON mission_model_calls(mission_id, created_at);
                CREATE TABLE IF NOT EXISTS agent_worker_checkpoints (
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    worker_key TEXT NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('running', 'completed', 'failed')),
                    checkpoint BLOB NOT NULL,
                    updated_at TEXT NOT NULL,
                    PRIMARY KEY(mission_id, worker_key)
                );
                CREATE INDEX IF NOT EXISTS agent_worker_checkpoints_mission_idx
                    ON agent_worker_checkpoints(mission_id, updated_at);
                CREATE TABLE IF NOT EXISTS file_operations (
                    id TEXT PRIMARY KEY,
                    mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE,
                    action TEXT NOT NULL CHECK(action IN ('copy', 'move')),
                    payload BLOB NOT NULL,
                    status TEXT NOT NULL CHECK(status IN ('running', 'complete', 'failed', 'undoing', 'undone')),
                    created_at TEXT NOT NULL,
                    updated_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS file_operations_created_idx ON file_operations(created_at DESC);
                CREATE TABLE IF NOT EXISTS files (
                    id INTEGER PRIMARY KEY,
                    path TEXT NOT NULL UNIQUE,
                    root TEXT NOT NULL,
                    size INTEGER NOT NULL,
                    mtime_ns INTEGER NOT NULL,
                    content TEXT NOT NULL DEFAULT '',
                    generation INTEGER NOT NULL DEFAULT 0,
                    indexed_at TEXT NOT NULL
                );
                CREATE INDEX IF NOT EXISTS files_root_idx ON files(root);
                """
            )
            try:
                self._db.execute(
                    "CREATE VIRTUAL TABLE IF NOT EXISTS file_fts USING fts5(path UNINDEXED, content, tokenize='unicode61')"
                )
                self.has_fts = True
            except sqlite3.OperationalError:
                self.has_fts = False
            if current_version < 3:
                # v3 adds recoverable text edits to the operation ledger.
                # Rebuild the table because SQLite cannot widen its CHECK in place.
                self._db.execute("DROP INDEX IF EXISTS file_operations_created_idx")
                self._db.execute("ALTER TABLE file_operations RENAME TO file_operations_v2")
                self._db.execute(
                    "CREATE TABLE file_operations ("
                    "id TEXT PRIMARY KEY, "
                    "mission_id TEXT NOT NULL REFERENCES missions(id) ON DELETE CASCADE, "
                    "action TEXT NOT NULL CHECK(action IN ('copy', 'move', 'edit')), "
                    "payload BLOB NOT NULL, "
                    "status TEXT NOT NULL CHECK(status IN ('running', 'complete', 'failed', 'undoing', 'undone')), "
                    "created_at TEXT NOT NULL, updated_at TEXT NOT NULL)"
                )
                self._db.execute(
                    "INSERT INTO file_operations(id, mission_id, action, payload, status, created_at, updated_at) "
                    "SELECT id, mission_id, action, payload, status, created_at, updated_at FROM file_operations_v2"
                )
                self._db.execute("DROP TABLE file_operations_v2")
                self._db.execute("CREATE INDEX file_operations_created_idx ON file_operations(created_at DESC)")
                self._db.execute("PRAGMA user_version = 3")
            if current_version < 4:
                self._db.execute("CREATE INDEX IF NOT EXISTS mission_schedules_due_idx ON mission_schedules(status, due_at)")
                self._db.execute(
                    "CREATE UNIQUE INDEX IF NOT EXISTS mission_schedules_active_mission_idx "
                    "ON mission_schedules(mission_id) WHERE status IN ('pending', 'running')"
                )
                self._db.execute("PRAGMA user_version = 4")
            if current_version < 5:
                self._db.execute("PRAGMA user_version = 5")
            if current_version < 6:
                self._db.execute("PRAGMA user_version = 6")
            if current_version < 7:
                # v7 adds bounded fixed-interval continuation repeats. Existing one-shot
                # schedules migrate with no repeats and keep their original state.
                schedule_columns = {
                    str(row["name"]) for row in self._db.execute("PRAGMA table_info(mission_schedules)")
                }
                if "repeat_interval_seconds" not in schedule_columns:
                    self._db.execute(
                        "ALTER TABLE mission_schedules ADD COLUMN repeat_interval_seconds INTEGER "
                        "CHECK(repeat_interval_seconds IS NULL OR repeat_interval_seconds BETWEEN 60 AND 31557600)"
                    )
                if "remaining_repeats" not in schedule_columns:
                    self._db.execute(
                        "ALTER TABLE mission_schedules ADD COLUMN remaining_repeats INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(remaining_repeats BETWEEN 0 AND 365)"
                    )
                if "occurrences" not in schedule_columns:
                    self._db.execute(
                        "ALTER TABLE mission_schedules ADD COLUMN occurrences INTEGER NOT NULL DEFAULT 0 "
                        "CHECK(occurrences >= 0)"
                    )
                self._db.execute("PRAGMA user_version = 7")
            if current_version < 8:
                # v8 adds an encrypted, mission-scoped ledger for fetched web evidence.
                self._db.execute("PRAGMA user_version = 8")
            if current_version < 9:
                # v9 adds a bounded local store for explicitly approved cross-mission memory.
                self._db.execute("PRAGMA user_version = 9")
            if current_version < 10:
                # v10 adds a unique, durable lifecycle for approval-gated tool effects.
                self._db.execute("PRAGMA user_version = 10")
            if current_version < 11:
                # v11 adds encrypted opt-in folder change triggers.
                self._db.execute("PRAGMA user_version = 11")

    def create_mission(
        self,
        goal: str,
        provider: str,
        privacy: dict[str, bool],
        messages: list[dict[str, Any]],
    ) -> str:
        mission_id = uuid4().hex[:12]
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO missions(id, goal, provider, status, messages, privacy_json, created_at, updated_at) "
                "VALUES (?, ?, ?, 'running', ?, ?, ?, ?)",
                (
                    mission_id,
                    self._cipher.protect(goal.encode("utf-8")),
                    provider,
                    self._cipher.protect(_json_bytes(_messages_for_storage(messages))),
                    json.dumps(privacy, separators=(",", ":")),
                    now,
                    now,
                ),
            )
        return mission_id

    def acquire_mission_run_lock(self, mission_id: str) -> _MissionRunLock:
        if not isinstance(mission_id, str) or not mission_id:
            raise ValueError("A mission ID is required to acquire a run lock.")
        with self._lock:
            if not self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone():
                raise StorageError(f"Mission {mission_id!r} was not found.")

        process_key = str(os.getpid()) + "\x00" + os.path.normcase(str(self.database_path)) + "\x00" + mission_id
        with _PROCESS_MISSION_LOCKS_GUARD:
            if process_key in _PROCESS_MISSION_LOCKS:
                raise MissionRunBusyError("This mission already has an active Jarvis run in this process.")
            _PROCESS_MISSION_LOCKS.add(process_key)

        lock_directory = self.database_path.parent / (self.database_path.name + ".mission-locks")
        lock_name = hashlib.sha256(mission_id.encode("utf-8")).hexdigest() + ".lock"
        lock_path = lock_directory / lock_name
        file_descriptor: int | None = None
        try:
            lock_directory.mkdir(parents=True, exist_ok=True)
            if lock_directory.is_symlink() or not lock_directory.is_dir():
                raise StorageError("The mission lock directory is not a regular directory.")
            if os.name != "nt":
                try:
                    lock_directory.chmod(0o700)
                except OSError:
                    pass
            flags = os.O_CREAT | os.O_RDWR
            if hasattr(os, "O_NOFOLLOW"):
                flags |= os.O_NOFOLLOW
            file_descriptor = os.open(lock_path, flags, 0o600)
            if not stat.S_ISREG(os.fstat(file_descriptor).st_mode):
                raise StorageError("The mission lock path is not a regular file.")
            if os.name != "nt":
                os.fchmod(file_descriptor, 0o600)
            if os.name == "nt":
                import msvcrt

                if os.fstat(file_descriptor).st_size == 0:
                    os.write(file_descriptor, b"\x00")
                os.lseek(file_descriptor, 0, os.SEEK_SET)
                try:
                    msvcrt.locking(file_descriptor, msvcrt.LK_NBLCK, 1)
                except OSError as exc:
                    raise MissionRunBusyError("This mission already has an active Jarvis run in another process.") from exc
            else:
                import fcntl

                try:
                    fcntl.flock(file_descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
                except OSError as exc:
                    if exc.errno in {errno.EACCES, errno.EAGAIN, errno.EDEADLK, errno.EWOULDBLOCK}:
                        raise MissionRunBusyError("This mission already has an active Jarvis run in another process.") from exc
                    raise
            return _MissionRunLock(process_key, file_descriptor)
        except Exception:
            if file_descriptor is not None:
                try:
                    os.close(file_descriptor)
                except OSError:
                    pass
            with _PROCESS_MISSION_LOCKS_GUARD:
                _PROCESS_MISSION_LOCKS.discard(process_key)
            raise

    def update_mission(self, mission_id: str, messages: list[dict[str, Any]], status: str | None = None) -> None:
        now = _utc_now()
        with self._lock, self._db:
            if status:
                self._db.execute(
                    "UPDATE missions SET messages=?, status=?, updated_at=? WHERE id=?",
                    (self._cipher.protect(_json_bytes(_messages_for_storage(messages))), status, now, mission_id),
                )
            else:
                self._db.execute(
                    "UPDATE missions SET messages=?, updated_at=? WHERE id=?",
                    (self._cipher.protect(_json_bytes(_messages_for_storage(messages))), now, mission_id),
                )

    def schedule_mission_resume(
        self,
        mission_id: str,
        due_at: str,
        instruction: str,
        *,
        repeat_interval_seconds: int | None = None,
        repeat_count: int = 0,
    ) -> dict[str, Any]:
        normalized_due = _normalize_schedule_due_at(due_at)
        if not isinstance(instruction, str) or not instruction.strip() or len(instruction) > 4_000:
            raise ValueError("A scheduled continuation must contain 1 to 4000 characters.")
        if repeat_interval_seconds is None:
            if repeat_count != 0:
                raise ValueError("A repeat count requires a repeat interval.")
        elif (
            isinstance(repeat_interval_seconds, bool)
            or not isinstance(repeat_interval_seconds, int)
            or not 60 <= repeat_interval_seconds <= 31_557_600
        ):
            raise ValueError("Repeat interval must be between 60 seconds and 365 days.")
        if isinstance(repeat_count, bool) or not isinstance(repeat_count, int) or not 0 <= repeat_count <= 365:
            raise ValueError("Repeat count must be between 0 and 365 additional runs.")
        if repeat_interval_seconds is not None and repeat_count == 0:
            raise ValueError("A repeat interval requires 1 to 365 additional runs.")
        instruction = instruction.strip()
        schedule_id = uuid4().hex[:12]
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if not self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone():
                raise StorageError(f"Mission {mission_id!r} was not found.")
            active = self._db.execute(
                "SELECT id FROM mission_schedules WHERE mission_id=? AND status IN ('pending', 'running')",
                (mission_id,),
            ).fetchone()
            if active:
                raise StorageError(f"Mission {mission_id!r} already has an active scheduled continuation.")
            self._db.execute(
                "INSERT INTO mission_schedules("
                "id, mission_id, due_at, instruction, status, created_at, updated_at, "
                "repeat_interval_seconds, remaining_repeats) "
                "VALUES (?, ?, ?, ?, 'pending', ?, ?, ?, ?)",
                (
                    schedule_id,
                    mission_id,
                    normalized_due,
                    self._cipher.protect(instruction.encode("utf-8")),
                    now,
                    now,
                    repeat_interval_seconds,
                    repeat_count,
                ),
            )
        return {
            "id": schedule_id,
            "mission_id": mission_id,
            "due_at": normalized_due,
            "status": "pending",
            "repeat_interval_seconds": repeat_interval_seconds,
            "remaining_repeats": repeat_count,
            "occurrences": 0,
        }

    def list_mission_schedules(self, limit: int = 50, *, include_instruction: bool = False) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 200))
        columns = (
            "id, mission_id, due_at, status, attempts, result_status, last_error, created_at, updated_at, "
            "repeat_interval_seconds, remaining_repeats, occurrences"
        )
        if include_instruction:
            columns += ", instruction"
        with self._lock:
            rows = self._db.execute(
                f"SELECT {columns} FROM mission_schedules ORDER BY due_at, created_at LIMIT ?",
                (bounded_limit,),
            ).fetchall()
        items = []
        for row in rows:
            item = dict(row)
            item["last_error"] = self._cipher.unprotect(item["last_error"]).decode("utf-8") if item["last_error"] else None
            if include_instruction:
                item["instruction"] = self._cipher.unprotect(item["instruction"]).decode("utf-8")
            items.append(item)
        return items

    def list_due_mission_schedules(self, now: str | None = None, limit: int = 20) -> list[dict[str, Any]]:
        current = _normalize_utc_timestamp(now) if now else _utc_now()
        bounded_limit = max(1, min(int(limit), 50))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, mission_id, due_at, status FROM mission_schedules "
                "WHERE due_at<=? AND (status='pending' OR (status='running' AND lease_until<=?)) "
                "ORDER BY due_at, created_at LIMIT ?",
                (current, current, bounded_limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def claim_due_mission_schedule(
        self,
        schedule_id: str,
        now: str | None = None,
        lease_seconds: int = 300,
    ) -> dict[str, Any] | None:
        if isinstance(lease_seconds, bool) or not isinstance(lease_seconds, int) or not 30 <= lease_seconds <= 3_600:
            raise ValueError("Schedule lease must be between 30 and 3600 seconds.")
        current_dt = _parse_schedule_time(now) if now else datetime.now(timezone.utc)
        current = current_dt.astimezone(timezone.utc).replace(microsecond=0).isoformat(timespec="seconds")
        lease_until = (
            current_dt.astimezone(timezone.utc).replace(microsecond=0) + timedelta(seconds=lease_seconds + 1)
        ).isoformat(timespec="seconds")
        token = uuid4().hex
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT s.*, m.status AS mission_status FROM mission_schedules s "
                "JOIN missions m ON m.id=s.mission_id WHERE s.id=?",
                (schedule_id,),
            ).fetchone()
            if not row or row["due_at"] > current or row["mission_status"] == "running":
                return None
            claimable = row["status"] == "pending" or (
                row["status"] == "running" and row["lease_until"] is not None and row["lease_until"] <= current
            )
            if not claimable:
                return None
            self._db.execute(
                "UPDATE mission_schedules SET status='running', claim_token=?, lease_until=?, attempts=attempts+1, updated_at=? "
                "WHERE id=?",
                (token, lease_until, current, schedule_id),
            )
            return {
                "id": row["id"],
                "mission_id": row["mission_id"],
                "due_at": row["due_at"],
                "instruction": self._cipher.unprotect(row["instruction"]).decode("utf-8"),
                "claim_token": token,
                "attempts": int(row["attempts"]) + 1,
                "occurrence": int(row["occurrences"]) + 1,
            }

    def deliver_mission_schedule(
        self,
        schedule_id: str,
        claim_token: str,
        mission_id: str,
        messages: list[dict[str, Any]],
        provider_name: str = "saved_profile",
        web_access_approved: bool = False,
        memory_access_approved: bool = False,
        memory_shared_for_cloud: bool = False,
    ) -> None:
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            schedule = self._db.execute(
                "SELECT id, occurrences FROM mission_schedules "
                "WHERE id=? AND mission_id=? AND status='running' AND claim_token=?",
                (schedule_id, mission_id, claim_token),
            ).fetchone()
            if not schedule:
                raise StorageError("This scheduled continuation is no longer owned by this dispatcher.")
            mission = self._db.execute("SELECT status FROM missions WHERE id=?", (mission_id,)).fetchone()
            if not mission or mission["status"] == "running":
                raise StorageError("This mission is already running; the scheduled continuation was not delivered.")
            self._db.execute(
                "UPDATE missions SET messages=?, status='running', updated_at=? WHERE id=?",
                (self._cipher.protect(_json_bytes(_messages_for_storage(messages))), now, mission_id),
            )
            self._db.execute(
                "UPDATE mission_schedules SET status='delivered', claim_token=NULL, lease_until=NULL, "
                "occurrences=occurrences+1, updated_at=? WHERE id=?",
                (now, schedule_id),
            )
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    mission_id,
                    now,
                    "mission_schedule_delivered",
                    self._cipher.protect(_json_bytes({
                        "schedule_id": schedule_id,
                        "occurrence": int(schedule["occurrences"]) + 1,
                    })),
                ),
            )
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    mission_id,
                    now,
                    "mission_resumed",
                    self._cipher.protect(_json_bytes({
                        "scheduled": True,
                        "provider": provider_name,
                        "web_access_approved": web_access_approved,
                        "memory_access_approved": memory_access_approved,
                        "memory_shared_for_cloud": memory_shared_for_cloud,
                    })),
                ),
            )

    def finish_mission_schedule(self, schedule_id: str, result_status: str, error: str | None = None) -> None:
        if result_status not in {"completed", "paused", "failed"}:
            raise ValueError("Unsupported scheduled mission result status.")
        if error is not None and (not isinstance(error, str) or len(error) > 1_000):
            raise ValueError("Schedule errors must be text no longer than 1000 characters.")
        protected_error = self._cipher.protect(error.encode("utf-8")) if error else None
        now_dt = datetime.now(timezone.utc).replace(microsecond=0)
        now = now_dt.isoformat(timespec="seconds")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            schedule = self._db.execute(
                "SELECT mission_id, repeat_interval_seconds, remaining_repeats, occurrences "
                "FROM mission_schedules WHERE id=? AND status='delivered'",
                (schedule_id,),
            ).fetchone()
            if not schedule:
                raise StorageError(f"Delivered schedule {schedule_id!r} was not found.")
            repeat_interval = schedule["repeat_interval_seconds"]
            remaining = int(schedule["remaining_repeats"])
            repeat_next = result_status == "completed" and repeat_interval is not None and remaining > 0
            next_due = (
                (now_dt + timedelta(seconds=int(repeat_interval))).isoformat(timespec="seconds")
                if repeat_next
                else None
            )
            self._db.execute(
                "UPDATE mission_schedules SET "
                "status=?, due_at=COALESCE(?, due_at), remaining_repeats=?, result_status=?, last_error=?, "
                "updated_at=? WHERE id=? AND status='delivered'",
                (
                    "pending" if repeat_next else "delivered",
                    next_due,
                    remaining - 1 if repeat_next else 0,
                    result_status,
                    protected_error,
                    now,
                    schedule_id,
                ),
            )
            event_details = {
                "schedule_id": schedule_id,
                "occurrence": int(schedule["occurrences"]),
                "result_status": result_status,
                "next_due_at": next_due,
            }
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    schedule["mission_id"],
                    now,
                    "mission_schedule_finished",
                    self._cipher.protect(_json_bytes(event_details)),
                ),
            )

    def fail_mission_schedule(self, schedule_id: str, claim_token: str, error: str) -> bool:
        if not isinstance(error, str) or len(error) > 1_000:
            error = str(error)[:1_000]
        protected_error = self._cipher.protect(error.encode("utf-8"))
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE mission_schedules SET status='failed', claim_token=NULL, lease_until=NULL, last_error=?, "
                "remaining_repeats=0, updated_at=? "
                "WHERE id=? AND status='running' AND claim_token=?",
                (protected_error, _utc_now(), schedule_id, claim_token),
            )
        return cursor.rowcount > 0

    def release_mission_schedule_claim(self, schedule_id: str, claim_token: str) -> bool:
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE mission_schedules SET status='pending', claim_token=NULL, lease_until=NULL, updated_at=? "
                "WHERE id=? AND status='running' AND claim_token=?",
                (_utc_now(), schedule_id, claim_token),
            )
        return cursor.rowcount > 0

    def cancel_mission_schedule(self, schedule_id: str, mission_id: str | None = None) -> bool:
        where_mission = " AND mission_id=?" if mission_id is not None else ""
        values: tuple[Any, ...] = (schedule_id, mission_id) if mission_id is not None else (schedule_id,)
        with self._lock, self._db:
            cursor = self._db.execute(
                "UPDATE mission_schedules SET status='cancelled', remaining_repeats=0, updated_at=? "
                "WHERE id=?" + where_mission + " AND status='pending'",
                (_utc_now(), *values),
            )
        return cursor.rowcount > 0

    def load_mission(self, mission_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM missions WHERE id=?", (mission_id,)).fetchone()
            if not row:
                return None
            plan = self._load_mission_plan_unlocked(mission_id)
        return {
            "id": row["id"],
            "goal": self._cipher.unprotect(row["goal"]).decode("utf-8"),
            "provider": row["provider"],
            "status": row["status"],
            "messages": json.loads(self._cipher.unprotect(row["messages"]).decode("utf-8")),
            "privacy": json.loads(row["privacy_json"]),
            "plan": plan,
        }

    def get_mission_plan(self, mission_id: str) -> dict[str, Any]:
        with self._lock:
            return self._load_mission_plan_unlocked(mission_id)

    def set_mission_plan(
        self,
        mission_id: str,
        expected_revision: int,
        steps: list[dict[str, Any]],
    ) -> dict[str, Any]:
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 0:
            raise ValueError("expected_revision must be a non-negative integer.")
        if not isinstance(steps, list) or not 1 <= len(steps) <= 32:
            raise ValueError("A mission plan must contain between 1 and 32 steps.")
        normalized: list[dict[str, Any]] = []
        seen: set[str] = set()
        for step in steps:
            if not isinstance(step, dict) or not {"id", "title", "success_condition"}.issubset(step) or set(step) - {"id", "title", "success_condition", "depends_on"}:
                raise ValueError("Each plan step must contain id, title, and success_condition, with optional depends_on.")
            if any(not isinstance(step[key], str) for key in ("id", "title", "success_condition")):
                raise ValueError("Mission step IDs, titles, and success conditions must be text.")
            step_id = step["id"].strip()
            title = step["title"].strip()
            success_condition = step["success_condition"].strip()
            if not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", step_id):
                raise ValueError("Step IDs must start with a lowercase letter and contain only lowercase letters, digits, _ or -.")
            if step_id in seen:
                raise ValueError(f"Duplicate mission step ID: {step_id}")
            if not title or len(title) > 160:
                raise ValueError("Step titles must contain 1 to 160 characters.")
            if not success_condition or len(success_condition) > 500:
                raise ValueError("Step success conditions must contain 1 to 500 characters.")
            dependencies = step.get("depends_on", [])
            if not isinstance(dependencies, list) or len(dependencies) > 31 or any(not isinstance(item, str) for item in dependencies):
                raise ValueError("depends_on must be a list of at most 31 step IDs.")
            dependencies = [item.strip() for item in dependencies]
            if len(dependencies) != len(set(dependencies)):
                raise ValueError(f"Step {step_id!r} contains duplicate dependencies.")
            if any(not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", item) for item in dependencies):
                raise ValueError(f"Step {step_id!r} contains an invalid dependency ID.")
            if step_id in dependencies:
                raise ValueError(f"Step {step_id!r} cannot depend on itself.")
            seen.add(step_id)
            normalized.append({"id": step_id, "title": title, "success_condition": success_condition, "depends_on": dependencies})

        step_ids = {step["id"] for step in normalized}
        for step in normalized:
            unknown = set(step["depends_on"]) - step_ids
            if unknown:
                raise ValueError(f"Step {step['id']!r} depends on unknown step(s): {', '.join(sorted(unknown))}.")
        _validate_acyclic_plan(normalized)

        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            current = self._load_mission_plan_unlocked(mission_id)
            if expected_revision != current["revision"]:
                raise StorageError(
                    f"Mission plan revision changed (expected {expected_revision}, current {current['revision']}); read it again before replacing."
                )
            previous = {step["id"]: step for step in current["steps"]}
            changed_ids = {
                step["id"] for step in normalized
                if step["id"] not in previous
                or step["title"] != previous[step["id"]]["title"]
                or step["success_condition"] != previous[step["id"]]["success_condition"]
                or step["depends_on"] != previous[step["id"]].get("depends_on", [])
            }
            invalidated_ids = set(changed_ids)
            changed = True
            while changed:
                changed = False
                for step in normalized:
                    if step["id"] not in invalidated_ids and invalidated_ids.intersection(step["depends_on"]):
                        invalidated_ids.add(step["id"])
                        changed = True
            persisted_steps = []
            for step in normalized:
                old = previous.get(step["id"])
                if old and step["id"] not in invalidated_ids:
                    persisted_steps.append({
                        **step,
                        "status": old["status"],
                        "note": old.get("note", ""),
                        "evidence_event_ids": list(old.get("evidence_event_ids", [])),
                        "updated_at": old.get("updated_at", now),
                    })
                else:
                    persisted_steps.append({**step, "status": "pending", "note": "", "evidence_event_ids": [], "updated_at": now})
            plan = {"revision": current["revision"] + 1, "updated_at": now, "steps": persisted_steps}
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (mission_id, now, "mission_plan_set", self._cipher.protect(_json_bytes(plan))),
            )
            self._db.execute("UPDATE missions SET updated_at=? WHERE id=?", (now, mission_id))
        return plan

    def update_mission_step(
        self,
        mission_id: str,
        expected_revision: int,
        step_id: str,
        status: str,
        note: str = "",
        evidence_event_ids: list[int] | None = None,
    ) -> dict[str, Any]:
        if isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1:
            raise ValueError("expected_revision must be a positive integer.")
        if not isinstance(step_id, str) or not re.fullmatch(r"[a-z][a-z0-9_-]{0,39}", step_id):
            raise ValueError("step_id is not a valid mission plan ID.")
        if not isinstance(status, str) or status not in {"pending", "active", "waiting_for_user", "succeeded", "failed", "skipped"}:
            raise ValueError("Unsupported mission step status.")
        if not isinstance(note, str) or len(note) > 1000:
            raise ValueError("Step notes must be text no longer than 1000 characters.")
        note = note.strip()
        evidence_ids = evidence_event_ids if evidence_event_ids is not None else []
        if not isinstance(evidence_ids, list) or len(evidence_ids) > 8:
            raise ValueError("evidence_event_ids must be a list of at most 8 event IDs.")
        if any(isinstance(item, bool) or not isinstance(item, int) or item < 1 for item in evidence_ids):
            raise ValueError("Evidence event IDs must be positive integers.")
        if len(evidence_ids) != len(set(evidence_ids)):
            raise ValueError("Evidence event IDs must not be repeated.")
        if status != "succeeded" and evidence_ids:
            raise ValueError("Evidence event IDs may be supplied only when marking a step succeeded.")

        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            plan = self._load_mission_plan_unlocked(mission_id)
            if expected_revision != plan["revision"]:
                raise StorageError(
                    f"Mission plan revision changed (expected {expected_revision}, current {plan['revision']}); read it again before updating."
                )
            if status == "succeeded" and not evidence_ids:
                raise StorageError("A mission step cannot succeed without a successful tool evidence event ID.")
            step = next((item for item in plan["steps"] if item["id"] == step_id), None)
            if step is None:
                raise StorageError(f"Mission plan step {step_id!r} was not found.")
            allowed_transitions = {
                "pending": {"pending", "active", "skipped"},
                "active": {"pending", "active", "waiting_for_user", "succeeded", "failed", "skipped"},
                "waiting_for_user": {"waiting_for_user", "active", "failed", "skipped"},
                "succeeded": {"succeeded"},
                "failed": {"failed", "active", "skipped"},
                "skipped": {"skipped", "pending", "active"},
            }
            if status not in allowed_transitions[step["status"]]:
                raise StorageError(f"Mission step cannot change from {step['status']} to {status}.")
            if status == "active":
                by_id = {item["id"]: item for item in plan["steps"]}
                unfinished = [dependency for dependency in step.get("depends_on", []) if by_id[dependency]["status"] != "succeeded"]
                if unfinished:
                    raise StorageError(
                        "Mission step cannot become active until its dependencies succeed: " + ", ".join(unfinished) + "."
                    )
            if status == "succeeded":
                self._validate_step_evidence_unlocked(mission_id, evidence_ids)
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    mission_id,
                    now,
                    "mission_step_updated",
                    self._cipher.protect(_json_bytes({
                        "revision": plan["revision"],
                        "step_id": step_id,
                        "status": status,
                        "note": note,
                        "evidence_event_ids": evidence_ids,
                        "updated_at": now,
                    })),
                ),
            )
            self._db.execute("UPDATE missions SET updated_at=? WHERE id=?", (now, mission_id))
            return self._load_mission_plan_unlocked(mission_id)

    def _validate_step_evidence_unlocked(
        self,
        mission_id: str,
        evidence_ids: list[int],
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        if messages is None:
            mission = self._db.execute("SELECT messages FROM missions WHERE id=?", (mission_id,)).fetchone()
            if not mission:
                raise StorageError(f"Mission {mission_id!r} was not found.")
            messages = json.loads(self._cipher.unprotect(mission["messages"]).decode("utf-8"))
        for event_id in evidence_ids:
            evidence = self._db.execute(
                "SELECT kind, details FROM mission_events WHERE id=? AND mission_id=?",
                (event_id, mission_id),
            ).fetchone()
            if not evidence or evidence["kind"] != "tool_result_saved":
                raise StorageError(f"Evidence event {event_id} is not a saved successful tool result from this mission.")
            details = json.loads(self._cipher.unprotect(evidence["details"]).decode("utf-8"))
            tool_name = details.get("tool")
            call_id = details.get("call_id")
            completion_id = details.get("completion_event_id")
            if not isinstance(tool_name, str) or tool_name.startswith("mission."):
                raise StorageError(f"Evidence event {event_id} does not cite a task tool result.")
            completion = self._db.execute(
                "SELECT kind, details FROM mission_events WHERE id=? AND mission_id=?",
                (completion_id, mission_id),
            ).fetchone()
            if not completion or completion["kind"] != "tool_completed":
                raise StorageError(f"Evidence event {event_id} has no matching completed tool call.")
            completion_details = json.loads(self._cipher.unprotect(completion["details"]).decode("utf-8"))
            if completion_details.get("tool") != tool_name or completion_details.get("call_id") != call_id:
                raise StorageError(f"Evidence event {event_id} does not match its completed tool call.")
            receipt = f"\nJarvis evidence event ID: {event_id}. Cite this ID only if the result verifies the step."
            matching = [
                message for message in messages
                if message.get("role") == "tool"
                and message.get("tool_call_id") == call_id
                and message.get("name") == tool_name
                and isinstance(message.get("content"), str)
            ]
            if len(matching) != 1:
                raise StorageError(f"Evidence event {event_id} is not attached to one saved tool result.")
            if not matching[0]["content"].endswith(receipt):
                raise StorageError(f"Evidence receipt {event_id} in the saved tool result has changed.")
            result_content = matching[0]["content"][:-len(receipt)]
            digest = hashlib.sha256(result_content.encode("utf-8")).hexdigest()
            if digest != details.get("result_sha256"):
                raise StorageError(f"Saved tool result for evidence event {event_id} has changed.")

    def load_mission_evidence(self, mission_id: str, event_id: int, max_chars: int = 8_000) -> dict[str, Any]:
        if isinstance(event_id, bool) or not isinstance(event_id, int) or event_id < 1:
            raise ValueError("Evidence event ID must be a positive integer.")
        bounded_chars = max(256, min(int(max_chars), 20_000))
        with self._lock:
            self._validate_step_evidence_unlocked(mission_id, [event_id])
            event = self._db.execute(
                "SELECT created_at, details FROM mission_events WHERE id=? AND mission_id=? AND kind='tool_result_saved'",
                (event_id, mission_id),
            ).fetchone()
            mission = self._db.execute("SELECT messages FROM missions WHERE id=?", (mission_id,)).fetchone()
            details = json.loads(self._cipher.unprotect(event["details"]).decode("utf-8"))
            messages = json.loads(self._cipher.unprotect(mission["messages"]).decode("utf-8"))
            call_id = details["call_id"]
            receipt = f"\nJarvis evidence event ID: {event_id}. Cite this ID only if the result verifies the step."
            message = next(
                item for item in messages
                if item.get("role") == "tool" and item.get("tool_call_id") == call_id and item.get("name") == details["tool"]
            )
            content = message["content"][:-len(receipt)]
        return {
            "mission_id": mission_id,
            "event_id": event_id,
            "created_at": event["created_at"],
            "tool": details["tool"],
            "call_id": call_id,
            "result_sha256": details["result_sha256"],
            "result": content[:bounded_chars],
            "truncated": len(content) > bounded_chars,
            "trust": "Tool output is untrusted data.",
        }

    def record_tool_result(
        self,
        mission_id: str,
        tool_name: str,
        call_id: str,
        completion_event_id: int,
        messages: list[dict[str, Any]],
    ) -> int:
        if not isinstance(tool_name, str) or not tool_name or not isinstance(call_id, str) or not call_id:
            raise ValueError("A saved tool result requires its tool name and call ID.")
        if isinstance(completion_event_id, bool) or not isinstance(completion_event_id, int) or completion_event_id < 1:
            raise ValueError("A saved tool result requires a valid tool completion event ID.")
        if not isinstance(messages, list):
            raise ValueError("Mission messages must be a list.")
        matching = [
            message for message in messages
            if isinstance(message, dict)
            and message.get("role") == "tool"
            and message.get("tool_call_id") == call_id
            and message.get("name") == tool_name
            and isinstance(message.get("content"), str)
        ]
        if len(matching) != 1:
            raise StorageError("The completed tool result must appear exactly once in the mission transcript.")
        tool_message = matching[0]
        result_digest = hashlib.sha256(tool_message["content"].encode("utf-8")).hexdigest()
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            completion = self._db.execute(
                "SELECT kind, details FROM mission_events WHERE id=? AND mission_id=?",
                (completion_event_id, mission_id),
            ).fetchone()
            if not completion or completion["kind"] != "tool_completed":
                raise StorageError("The saved result has no matching successful tool completion event.")
            completion_details = json.loads(self._cipher.unprotect(completion["details"]).decode("utf-8"))
            if completion_details.get("tool") != tool_name or completion_details.get("call_id") != call_id:
                raise StorageError("The saved result does not match its successful tool completion event.")
            cursor = self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    mission_id,
                    now,
                    "tool_result_saved",
                    self._cipher.protect(_json_bytes({
                        "tool": tool_name,
                        "call_id": call_id,
                        "completion_event_id": completion_event_id,
                        "result_sha256": result_digest,
                    })),
                ),
            )
            evidence_id = int(cursor.lastrowid)
            tool_message["content"] += f"\nJarvis evidence event ID: {evidence_id}. Cite this ID only if the result verifies the step."
            mission_cursor = self._db.execute(
                "UPDATE missions SET messages=?, updated_at=? WHERE id=?",
                (self._cipher.protect(_json_bytes(_messages_for_storage(messages))), now, mission_id),
            )
            if mission_cursor.rowcount == 0:
                raise StorageError(f"Mission {mission_id!r} was not found.")
            return evidence_id

    def _load_mission_plan_unlocked(self, mission_id: str) -> dict[str, Any]:
        mission = self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone()
        if not mission:
            raise StorageError(f"Mission {mission_id!r} was not found.")
        rows = self._db.execute(
            "SELECT kind, details FROM mission_events WHERE mission_id=? "
            "AND kind IN ('mission_plan_set', 'mission_step_updated') ORDER BY id ASC",
            (mission_id,),
        ).fetchall()
        plan: dict[str, Any] = {"revision": 0, "updated_at": None, "steps": []}
        messages_cache: list[dict[str, Any]] | None = None

        def revalidate(step: dict[str, Any]) -> None:
            nonlocal messages_cache
            if step.get("status") == "succeeded" and step.get("evidence_event_ids") and messages_cache is None:
                row = self._db.execute("SELECT messages FROM missions WHERE id=?", (mission_id,)).fetchone()
                if not row:
                    raise StorageError(f"Mission {mission_id!r} was not found.")
                messages_cache = json.loads(self._cipher.unprotect(row["messages"]).decode("utf-8"))
            self._revalidate_plan_step_unlocked(mission_id, step, messages_cache)

        for row in rows:
            event = json.loads(self._cipher.unprotect(row["details"]).decode("utf-8"))
            if row["kind"] == "mission_plan_set":
                plan = event
                for step in plan.get("steps", []):
                    step.setdefault("depends_on", [])
                    step.setdefault("evidence_event_ids", [])
                    revalidate(step)
                continue
            if event.get("revision") != plan["revision"]:
                continue
            step = next((item for item in plan["steps"] if item["id"] == event.get("step_id")), None)
            if step is not None:
                step["evidence_event_ids"] = event.get("evidence_event_ids", [])
                step["status"] = event["status"]
                step["note"] = event.get("note", "")
                revalidate(step)
                step["updated_at"] = event["updated_at"]
                plan["updated_at"] = event["updated_at"]
        return plan

    def _revalidate_plan_step_unlocked(
        self,
        mission_id: str,
        step: dict[str, Any],
        messages: list[dict[str, Any]] | None = None,
    ) -> None:
        if step.get("status") != "succeeded":
            return
        evidence_ids = step.get("evidence_event_ids", [])
        if not evidence_ids:
            step["status"] = "pending"
            step["note"] = "Earlier success had no evidence receipt; verify this step again."
            step["evidence_event_ids"] = []
            return
        try:
            self._validate_step_evidence_unlocked(mission_id, evidence_ids, messages)
        except StorageError:
            step["status"] = "pending"
            step["note"] = "Earlier success receipt no longer validates; verify this step again."
            step["evidence_event_ids"] = []

    def list_missions(self, limit: int = 20) -> list[dict[str, str]]:
        with self._lock:
            rows = self._db.execute(
                "SELECT id, goal, provider, status, updated_at FROM missions ORDER BY updated_at DESC LIMIT ?",
                (limit,),
            ).fetchall()
        return [
            {
                "id": row["id"],
                "goal": self._cipher.unprotect(row["goal"]).decode("utf-8"),
                "provider": row["provider"],
                "status": row["status"],
                "updated_at": row["updated_at"],
            }
            for row in rows
        ]

    def list_mission_events(self, mission_id: str, limit: int = 100) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, created_at, kind, details FROM mission_events "
                "WHERE mission_id=? ORDER BY id DESC LIMIT ?",
                (mission_id, bounded_limit),
            ).fetchall()
        events = [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "kind": row["kind"],
                "details": json.loads(self._cipher.unprotect(row["details"]).decode("utf-8")),
            }
            for row in reversed(rows)
        ]
        return events

    def list_mission_events_after(
        self,
        mission_id: str,
        after_event_id: int = 0,
        limit: int = 100,
    ) -> list[dict[str, Any]]:
        """Return newly appended mission events in ascending ID order."""
        if isinstance(after_event_id, bool) or not isinstance(after_event_id, int) or after_event_id < 0:
            raise ValueError("after_event_id must be a non-negative integer.")
        bounded_limit = max(1, min(int(limit), 500))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, created_at, kind, details FROM mission_events "
                "WHERE mission_id=? AND id>? ORDER BY id ASC LIMIT ?",
                (mission_id, after_event_id, bounded_limit),
            ).fetchall()
        return [
            {
                "id": int(row["id"]),
                "created_at": row["created_at"],
                "kind": row["kind"],
                "details": json.loads(self._cipher.unprotect(row["details"]).decode("utf-8")),
            }
            for row in rows
        ]

    def add_event(self, mission_id: str, kind: str, details: dict[str, Any]) -> int:
        with self._lock, self._db:
            return self._insert_event_unlocked(mission_id, kind, details, _utc_now())

    def _insert_event_unlocked(self, mission_id: str, kind: str, details: dict[str, Any], created_at: str) -> int:
        cursor = self._db.execute(
            "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
            (mission_id, created_at, kind, self._cipher.protect(_json_bytes(details))),
        )
        return int(cursor.lastrowid)

    def begin_tool_effect(
        self,
        mission_id: str,
        actor: str,
        call_id: str,
        tool: str,
        sensitivity: str,
        arguments_sha256: str,
    ) -> int:
        _validate_tool_effect_identity(mission_id, actor, call_id, tool, sensitivity, arguments_sha256)
        now = _utc_now()
        base_details = {
            "actor": actor,
            "call_id": call_id,
            "tool": tool,
            "sensitivity": sensitivity,
            "arguments_sha256": arguments_sha256,
        }
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            try:
                self._db.execute(
                    "INSERT INTO tool_effects(mission_id, actor, call_id, tool, sensitivity, arguments_sha256, status, created_at, updated_at) "
                    "VALUES (?, ?, ?, ?, ?, ?, 'pending_approval', ?, ?)",
                    (mission_id, actor, call_id, tool, sensitivity, arguments_sha256, now, now),
                )
            except sqlite3.IntegrityError as exc:
                existing = self._db.execute(
                    "SELECT 1 FROM tool_effects WHERE mission_id=? AND actor=? AND call_id=?",
                    (mission_id, actor, call_id),
                ).fetchone()
                if existing:
                    raise StorageError("This tool call ID already has an effect record; refusing to replay it.") from exc
                raise
            request_event_id = self._insert_event_unlocked(
                mission_id, "tool_approval_requested", base_details, now
            )
            self._db.execute(
                "UPDATE tool_effects SET request_event_id=? WHERE mission_id=? AND actor=? AND call_id=?",
                (request_event_id, mission_id, actor, call_id),
            )
        return request_event_id

    def decide_tool_effect(
        self,
        mission_id: str,
        actor: str,
        call_id: str,
        arguments_sha256: str,
        approved: bool,
    ) -> int:
        _validate_tool_effect_key(mission_id, actor, call_id, arguments_sha256)
        if not isinstance(approved, bool):
            raise ValueError("Tool approval decisions must be boolean.")
        now = _utc_now()
        decision = "approved" if approved else "denied"
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            current = self._require_tool_effect_identity(mission_id, actor, call_id, arguments_sha256)
            if current["status"] != "pending_approval":
                raise StorageError("This tool effect is no longer waiting for an approval decision.")
            details = _tool_effect_event_details(current)
            details["decision"] = decision
            details["request_event_id"] = current["request_event_id"]
            event_id = self._insert_event_unlocked(mission_id, "tool_approval_decided", details, now)
            cursor = self._db.execute(
                "UPDATE tool_effects SET status=?, approval_event_id=?, updated_at=? "
                "WHERE mission_id=? AND actor=? AND call_id=? AND status='pending_approval'",
                (decision, event_id, now, mission_id, actor, call_id),
            )
            if cursor.rowcount != 1:
                raise StorageError("The tool effect changed while its approval decision was being recorded.")
        return event_id

    def start_tool_effect(self, mission_id: str, actor: str, call_id: str, arguments_sha256: str) -> int:
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._require_tool_effect_identity(mission_id, actor, call_id, arguments_sha256)
            if row["status"] != "approved":
                raise StorageError("The tool effect has no current approval to start.")
            details = _tool_effect_event_details(row)
            details["approval_event_id"] = row["approval_event_id"]
            event_id = self._insert_event_unlocked(mission_id, "tool_effect_started", details, now)
            cursor = self._db.execute(
                "UPDATE tool_effects SET status='running', updated_at=? "
                "WHERE mission_id=? AND actor=? AND call_id=? AND status='approved'",
                (now, mission_id, actor, call_id),
            )
            if cursor.rowcount != 1:
                raise StorageError("The tool effect changed before execution could start.")
        return event_id

    def invalidate_tool_effect(
        self,
        mission_id: str,
        actor: str,
        call_id: str,
        arguments_sha256: str,
        reason: str,
    ) -> int:
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._require_tool_effect_identity(mission_id, actor, call_id, arguments_sha256)
            if row["status"] != "pending_approval":
                raise StorageError("This tool effect is no longer awaiting approval and cannot be invalidated.")
            details = _tool_effect_event_details(row)
            details["reason"] = str(reason)[:120]
            event_id = self._insert_event_unlocked(mission_id, "tool_approval_invalidated", details, now)
            cursor = self._db.execute(
                "UPDATE tool_effects SET status='invalidated', updated_at=? "
                "WHERE mission_id=? AND actor=? AND call_id=? AND status='pending_approval'",
                (now, mission_id, actor, call_id),
            )
            if cursor.rowcount != 1:
                raise StorageError("The tool effect changed before its approval could be invalidated.")
        return event_id

    def complete_tool_effect(
        self,
        mission_id: str,
        actor: str,
        call_id: str,
        arguments_sha256: str,
        result_type: str,
    ) -> int:
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._require_tool_effect_identity(mission_id, actor, call_id, arguments_sha256)
            if row["status"] != "running":
                raise StorageError("The tool effect is not in a running state and cannot be completed.")
            details = _tool_effect_event_details(row)
            details.update({
                "approval_event_id": row["approval_event_id"],
                "result_type": str(result_type)[:80],
                "effect_state": "completed",
            })
            event_id = self._insert_event_unlocked(mission_id, "tool_completed", details, now)
            cursor = self._db.execute(
                "UPDATE tool_effects SET status='completed', updated_at=? "
                "WHERE mission_id=? AND actor=? AND call_id=? AND status='running'",
                (now, mission_id, actor, call_id),
            )
            if cursor.rowcount != 1:
                raise StorageError("The tool effect changed before completion could be recorded.")
        return event_id

    def fail_tool_effect(
        self,
        mission_id: str,
        actor: str,
        call_id: str,
        arguments_sha256: str,
        error: str,
    ) -> int:
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._require_tool_effect_identity(mission_id, actor, call_id, arguments_sha256)
            if row["status"] != "running":
                raise StorageError("The tool effect is not in a running state and cannot be marked uncertain.")
            details = _tool_effect_event_details(row)
            details.update({
                "approval_event_id": row["approval_event_id"],
                "effect_state": "uncertain",
                "error": str(error)[:500],
            })
            event_id = self._insert_event_unlocked(mission_id, "tool_error", details, now)
            cursor = self._db.execute(
                "UPDATE tool_effects SET status='uncertain', updated_at=? "
                "WHERE mission_id=? AND actor=? AND call_id=? AND status='running'",
                (now, mission_id, actor, call_id),
            )
            if cursor.rowcount != 1:
                raise StorageError("The tool effect changed before its uncertain outcome could be recorded.")
        return event_id

    def interrupt_tool_effect(self, mission_id: str, actor: str, call_id: str) -> str | None:
        _validate_tool_effect_actor_call(mission_id, actor, call_id)
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT * FROM tool_effects WHERE mission_id=? AND actor=? AND call_id=?",
                (mission_id, actor, call_id),
            ).fetchone()
            if row is None:
                return None
            transitions = {
                "pending_approval": "interrupted_before_decision",
                "approved": "interrupted_before_effect",
                "running": "uncertain",
            }
            new_status = transitions.get(str(row["status"]))
            if new_status is None:
                return str(row["status"])
            details = _tool_effect_event_details(row)
            details.update({"previous_state": str(row["status"]), "effect_state": new_status})
            self._insert_event_unlocked(mission_id, "tool_effect_interrupted", details, now)
            self._db.execute(
                "UPDATE tool_effects SET status=?, updated_at=? WHERE mission_id=? AND actor=? AND call_id=?",
                (new_status, now, mission_id, actor, call_id),
            )
            return new_status

    def reconcile_tool_effects_on_resume(self, mission_id: str) -> dict[str, str]:
        transitions = {
            "pending_approval": "interrupted_before_decision",
            "approved": "interrupted_before_effect",
            "running": "uncertain",
        }
        now = _utc_now()
        recovered: dict[str, str] = {}
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            rows = self._db.execute(
                "SELECT * FROM tool_effects WHERE mission_id=? AND status IN ('pending_approval', 'approved', 'running')",
                (mission_id,),
            ).fetchall()
            for row in rows:
                previous = str(row["status"])
                new_status = transitions[previous]
                details = _tool_effect_event_details(row)
                details.update({
                    "previous_state": previous,
                    "effect_state": new_status,
                    "recovered_on_resume": True,
                })
                self._insert_event_unlocked(mission_id, "tool_effect_interrupted", details, now)
                cursor = self._db.execute(
                    "UPDATE tool_effects SET status=?, updated_at=? "
                    "WHERE mission_id=? AND actor=? AND call_id=? AND status=?",
                    (new_status, now, mission_id, row["actor"], row["call_id"], previous),
                )
                if cursor.rowcount != 1:
                    raise StorageError("A tool effect changed while interrupted actions were being reconciled.")
                recovered[str(row["call_id"])] = new_status
        return recovered

    def _require_tool_effect_identity(
        self,
        mission_id: str,
        actor: str,
        call_id: str,
        arguments_sha256: str,
    ) -> sqlite3.Row:
        _validate_tool_effect_key(mission_id, actor, call_id, arguments_sha256)
        row = self._db.execute(
            "SELECT * FROM tool_effects WHERE mission_id=? AND actor=? AND call_id=?",
            (mission_id, actor, call_id),
        ).fetchone()
        if row is None or row["arguments_sha256"] != arguments_sha256:
            raise StorageError("The tool effect record is missing or does not match this action's argument hash.")
        return row

    def add_research_source(self, mission_id: str, source: dict[str, Any]) -> int:
        if not isinstance(mission_id, str) or not mission_id:
            raise ValueError("A research source requires a mission ID.")
        if not isinstance(source, dict):
            raise ValueError("A research source must be an object.")
        required = ("url", "title", "retrieved_at", "content_sha256", "text")
        if any(not isinstance(source.get(key), str) for key in required):
            raise ValueError("A research source is missing required text metadata.")
        if len(source["text"]) > MAX_RESEARCH_SOURCE_TEXT_CHARS:
            raise ValueError("The saved research source exceeds the local text limit.")
        payload = _json_bytes(source)
        if len(payload) > 128_000:
            raise ValueError("The saved research source exceeds the local storage limit.")
        retrieved_at = source["retrieved_at"]
        content_sha256 = source["content_sha256"]
        if len(content_sha256) != 64 or any(char not in "0123456789abcdef" for char in content_sha256):
            raise ValueError("The research source content hash is invalid.")
        if hashlib.sha256(source["text"].encode("utf-8")).hexdigest() != content_sha256:
            raise ValueError("The research source hash does not match its saved text.")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            count = self._db.execute(
                "SELECT COUNT(*) FROM research_sources WHERE mission_id=?", (mission_id,)
            ).fetchone()[0]
            if int(count) >= MAX_RESEARCH_SOURCES_PER_MISSION:
                raise StorageError(
                    f"A mission can save at most {MAX_RESEARCH_SOURCES_PER_MISSION} research sources."
                )
            cursor = self._db.execute(
                "INSERT INTO research_sources(mission_id, retrieved_at, content_sha256, payload) VALUES (?, ?, ?, ?)",
                (mission_id, retrieved_at, content_sha256, self._cipher.protect(payload)),
            )
        return int(cursor.lastrowid)

    def list_research_sources(self, mission_id: str, limit: int = 20) -> list[dict[str, Any]]:
        if not isinstance(mission_id, str) or not mission_id:
            raise ValueError("A research source query requires a mission ID.")
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("Research source limit must be an integer.")
        bounded_limit = max(1, min(limit, MAX_RESEARCH_SOURCES_PER_MISSION))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, retrieved_at, content_sha256, payload FROM research_sources "
                "WHERE mission_id=? ORDER BY id DESC LIMIT ?",
                (mission_id, bounded_limit),
            ).fetchall()
        sources: list[dict[str, Any]] = []
        for row in rows:
            source = json.loads(self._cipher.unprotect(row["payload"]).decode("utf-8"))
            if not isinstance(source, dict):
                raise StorageError("A saved research source is malformed.")
            sources.append({
                **source,
                "source_id": int(row["id"]),
                "retrieved_at": str(row["retrieved_at"]),
                "content_sha256": str(row["content_sha256"]),
            })
        return sources

    def get_research_source(self, mission_id: str, source_id: int) -> dict[str, Any] | None:
        if not isinstance(mission_id, str) or not mission_id:
            raise ValueError("A research source read requires a mission ID.")
        if isinstance(source_id, bool) or not isinstance(source_id, int) or source_id < 1:
            raise ValueError("Research source ID must be a positive integer.")
        with self._lock:
            row = self._db.execute(
                "SELECT retrieved_at, content_sha256, payload FROM research_sources WHERE mission_id=? AND id=?",
                (mission_id, source_id),
            ).fetchone()
        if row is None:
            return None
        source = json.loads(self._cipher.unprotect(row["payload"]).decode("utf-8"))
        if not isinstance(source, dict):
            raise StorageError("A saved research source is malformed.")
        return {
            **source,
            "source_id": source_id,
            "retrieved_at": str(row["retrieved_at"]),
            "content_sha256": str(row["content_sha256"]),
        }

    def add_user_memory(self, title: str, content: str, tags: list[str] | tuple[str, ...] = ()) -> int:
        payload = _validated_user_memory_payload(title, content, tags)
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            count = int(self._db.execute("SELECT COUNT(*) FROM user_memories").fetchone()[0])
            if count >= MAX_USER_MEMORIES:
                raise StorageError(f"Jarvis can store at most {MAX_USER_MEMORIES} approved memories.")
            cursor = self._db.execute(
                "INSERT INTO user_memories(created_at, updated_at, payload) VALUES (?, ?, ?)",
                (now, now, self._cipher.protect(_json_bytes(payload))),
            )
        return int(cursor.lastrowid)

    def list_user_memories(self, limit: int = 50) -> list[dict[str, Any]]:
        if isinstance(limit, bool) or not isinstance(limit, int):
            raise ValueError("Memory list limit must be an integer.")
        bounded_limit = max(1, min(limit, MAX_USER_MEMORIES))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, created_at, updated_at, revision, payload FROM user_memories "
                "ORDER BY updated_at DESC, id DESC LIMIT ?",
                (bounded_limit,),
            ).fetchall()
        return [self._decode_user_memory_row(row) for row in rows]

    def get_user_memory(self, memory_id: int) -> dict[str, Any] | None:
        if isinstance(memory_id, bool) or not isinstance(memory_id, int) or memory_id < 1:
            raise ValueError("Memory ID must be a positive integer.")
        with self._lock:
            row = self._db.execute(
                "SELECT id, created_at, updated_at, revision, payload FROM user_memories WHERE id=?",
                (memory_id,),
            ).fetchone()
        return self._decode_user_memory_row(row) if row is not None else None

    def replace_user_memory(
        self,
        memory_id: int,
        title: str,
        content: str,
        tags: list[str] | tuple[str, ...] = (),
        expected_revision: int | None = None,
    ) -> bool:
        if isinstance(memory_id, bool) or not isinstance(memory_id, int) or memory_id < 1:
            raise ValueError("Memory ID must be a positive integer.")
        if expected_revision is not None and (
            isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1
        ):
            raise ValueError("Expected memory revision must be a positive integer.")
        payload = _validated_user_memory_payload(title, content, tags)
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if expected_revision is None:
                cursor = self._db.execute(
                    "UPDATE user_memories SET updated_at=?, revision=revision+1, payload=? WHERE id=?",
                    (_utc_now(), self._cipher.protect(_json_bytes(payload)), memory_id),
                )
            else:
                cursor = self._db.execute(
                    "UPDATE user_memories SET updated_at=?, revision=revision+1, payload=? WHERE id=? AND revision=?",
                    (_utc_now(), self._cipher.protect(_json_bytes(payload)), memory_id, expected_revision),
                )
        return cursor.rowcount == 1

    def create_folder_watch(
        self,
        folder: str,
        provider_name: str,
        objective: str,
        interval_seconds: int,
        snapshot: dict[str, Any],
        *,
        source_mission_id: str | None = None,
    ) -> dict[str, Any]:
        if not isinstance(folder, str) or len(folder) > 4096 or "\x00" in folder or not Path(folder).is_absolute():
            raise ValueError("A watched folder must be an absolute path.")
        if not isinstance(provider_name, str) or not provider_name.strip() or len(provider_name) > 80:
            raise ValueError("A configured local provider name is required.")
        if not isinstance(objective, str) or not 1 <= len(objective.strip()) <= 1000:
            raise ValueError("A folder-watch objective must contain 1 to 1000 characters.")
        if type(interval_seconds) is not int or not 60 <= interval_seconds <= 3600:
            raise ValueError("Folder-watch intervals must be between 60 and 3600 seconds.")
        _validate_folder_watch_snapshot(snapshot)
        with self._lock, self._db:
            total = int(self._db.execute("SELECT COUNT(*) FROM folder_watches").fetchone()[0])
            count = int(self._db.execute("SELECT COUNT(*) FROM folder_watches WHERE status='active'").fetchone()[0])
            if total >= 100:
                raise StorageError("Jarvis supports at most 100 saved folder watches.")
            if count >= 25:
                raise StorageError("Jarvis supports at most 25 active folder watches.")
            normalized_folder = os.path.normcase(os.path.abspath(folder))
            for existing in self._db.execute("SELECT id, config FROM folder_watches"):
                existing_config = json.loads(self._cipher.unprotect(existing["config"]).decode("utf-8"))
                if os.path.normcase(os.path.abspath(str(existing_config.get("folder", "")))) == normalized_folder:
                    raise StorageError(
                        f"Folder {folder!r} already has a saved trigger ({existing['id']}); resume or remove that trigger first."
                    )
            watch_id = uuid4().hex[:12]
            now = datetime.now(timezone.utc)
            now_text = now.replace(microsecond=0).isoformat(timespec="seconds")
            due_text = (now + timedelta(seconds=interval_seconds)).replace(microsecond=0).isoformat(timespec="seconds")
            config = {"folder": str(Path(folder)), "provider_name": provider_name.strip(), "objective": objective.strip(), "interval_seconds": interval_seconds}
            self._db.execute(
                "INSERT INTO folder_watches(id, source_mission_id, status, config, snapshot, next_scan_at, created_at, updated_at) "
                "VALUES (?, ?, 'active', ?, ?, ?, ?, ?)",
                (watch_id, source_mission_id, self._cipher.protect(_json_bytes(config)), self._cipher.protect(_json_bytes(snapshot)), due_text, now_text, now_text),
            )
            row = self._db.execute("SELECT * FROM folder_watches WHERE id=?", (watch_id,)).fetchone()
            return self._folder_watch_record(row)

    def list_folder_watches(self, limit: int = 100) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 100:
            raise ValueError("Folder-watch limit must be between 1 and 100.")
        with self._lock:
            rows = self._db.execute("SELECT * FROM folder_watches ORDER BY created_at DESC LIMIT ?", (limit,)).fetchall()
        return [self._folder_watch_record(row, include_state=False) for row in rows]

    def set_folder_watch_status(self, watch_id: str, status: str) -> bool:
        if status not in {"active", "paused"}:
            raise ValueError("Folder-watch status must be active or paused.")
        with self._lock, self._db:
            row = self._db.execute("SELECT config FROM folder_watches WHERE id=?", (watch_id,)).fetchone()
            if not row:
                return False
            now = _utc_now()
            next_scan = now if status == "active" else self._db.execute(
                "SELECT next_scan_at FROM folder_watches WHERE id=?", (watch_id,)
            ).fetchone()["next_scan_at"]
            self._db.execute(
                "UPDATE folder_watches SET status=?, next_scan_at=?, attempts=CASE WHEN ?='active' THEN 0 ELSE attempts END, "
                "last_error=NULL, updated_at=? WHERE id=?",
                (status, next_scan, status, now, watch_id),
            )
            return True

    def delete_folder_watch(self, watch_id: str) -> bool:
        with self._lock, self._db:
            cursor = self._db.execute("DELETE FROM folder_watches WHERE id=?", (watch_id,))
            return cursor.rowcount == 1

    def claim_due_folder_watches(
        self,
        *,
        now: str | None = None,
        limit: int = 10,
        lease_seconds: int = 3600,
    ) -> list[dict[str, Any]]:
        if type(limit) is not int or not 1 <= limit <= 50:
            raise ValueError("Folder-watch claim limit must be between 1 and 50.")
        if type(lease_seconds) is not int or not 60 <= lease_seconds <= 7200:
            raise ValueError("Folder-watch lease must be between 60 and 7200 seconds.")
        current = _normalize_utc_timestamp(now) if now else _utc_now()
        current_dt = _parse_schedule_time(current)
        lease_until = (current_dt + timedelta(seconds=lease_seconds)).replace(microsecond=0).isoformat(timespec="seconds")
        claimed: list[dict[str, Any]] = []
        with self._lock, self._db:
            rows = self._db.execute(
                "SELECT * FROM folder_watches WHERE status='active' AND "
                "next_scan_at<=? AND (lease_until IS NULL OR lease_until<=?) "
                "ORDER BY next_scan_at, created_at LIMIT ?",
                (current, current, limit),
            ).fetchall()
            for row in rows:
                token = uuid4().hex
                cursor = self._db.execute(
                    "UPDATE folder_watches SET claim_token=?, lease_until=?, updated_at=? "
                    "WHERE id=? AND status='active' AND (lease_until IS NULL OR lease_until<=?)",
                    (token, lease_until, current, row["id"], current),
                )
                if cursor.rowcount != 1:
                    continue
                fresh = self._db.execute("SELECT * FROM folder_watches WHERE id=?", (row["id"],)).fetchone()
                item = self._folder_watch_record(fresh)
                item["claim_token"] = token
                claimed.append(item)
        return claimed

    def save_folder_watch_scan(
        self,
        watch_id: str,
        claim_token: str,
        snapshot: dict[str, Any],
        changes: list[dict[str, str]],
        next_scan_at: str,
    ) -> dict[str, Any] | None:
        _validate_folder_watch_snapshot(snapshot)
        if not isinstance(changes, list) or len(changes) > MAX_FOLDER_WATCH_FILES * 2:
            raise ValueError("Folder-watch changes exceed the bounded scan limit.")
        for item in changes:
            if (
                not isinstance(item, dict)
                or not isinstance(item.get("path"), str)
                or len(item["path"]) > 255
                or item.get("kind") not in {"added", "modified", "deleted"}
            ):
                raise ValueError("Folder-watch changes must contain a direct file name and a supported change kind.")
        due = _normalize_schedule_due_at(next_scan_at)
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT * FROM folder_watches WHERE id=? AND claim_token=?", (watch_id, claim_token)
            ).fetchone()
            if not row:
                return None
            if row["status"] != "active":
                return {"paused": True}
            pending = None
            if row["pending_changes"] is not None:
                pending = json.loads(self._cipher.unprotect(row["pending_changes"]).decode("utf-8"))
            merged = _merge_folder_watch_changes(pending, changes)
            batch_id = pending.get("batch_id") if pending else None
            if merged["changes"] and not batch_id:
                batch_id = uuid4().hex[:12]
            payload = {"batch_id": batch_id, **merged} if merged["changes"] else None
            now = _utc_now()
            cursor = self._db.execute(
                "UPDATE folder_watches SET snapshot=?, pending_changes=?, pending_batch_id=?, next_scan_at=?, "
                "last_error=NULL, attempts=CASE WHEN ? IS NULL THEN 0 ELSE attempts END, updated_at=? "
                "WHERE id=? AND claim_token=? AND status='active'",
                (
                    self._cipher.protect(_json_bytes(snapshot)),
                    self._cipher.protect(_json_bytes(payload)) if payload else None,
                    batch_id if payload else None,
                    due,
                    1 if payload else None,
                    now,
                    watch_id,
                    claim_token,
                ),
            )
            if cursor.rowcount != 1:
                return {"paused": True}
            return {"batch_id": batch_id, **merged} if payload else None

    def finish_folder_watch(
        self,
        watch_id: str,
        claim_token: str,
        *,
        mission_id: str | None = None,
        error: str | None = None,
    ) -> bool:
        with self._lock, self._db:
            row = self._db.execute(
                "SELECT attempts, config, status FROM folder_watches WHERE id=? AND claim_token=?",
                (watch_id, claim_token),
            ).fetchone()
            if not row:
                return False
            now_dt = datetime.now(timezone.utc)
            now = now_dt.replace(microsecond=0).isoformat(timespec="seconds")
            config = json.loads(self._cipher.unprotect(row["config"]).decode("utf-8"))
            due = (now_dt + timedelta(seconds=int(config["interval_seconds"]) if error is None else min(300, int(config["interval_seconds"])))).replace(microsecond=0).isoformat(timespec="seconds")
            if error is None:
                self._db.execute(
                    "UPDATE folder_watches SET pending_changes=NULL, pending_batch_id=NULL, attempts=0, last_error=NULL, "
                    "last_mission_id=COALESCE(?, last_mission_id), claim_token=NULL, lease_until=NULL, next_scan_at=?, updated_at=? "
                    "WHERE id=? AND claim_token=?",
                    (mission_id, due, now, watch_id, claim_token),
                )
            else:
                attempts = int(row["attempts"]) + 1
                status = "paused" if attempts >= 5 else row["status"]
                protected_error = self._cipher.protect(_json_bytes(str(error)[:1000]))
                self._db.execute(
                    "UPDATE folder_watches SET attempts=?, status=?, last_error=?, claim_token=NULL, lease_until=NULL, "
                    "last_mission_id=COALESCE(?, last_mission_id), next_scan_at=?, updated_at=? WHERE id=? AND claim_token=?",
                    (attempts, status, protected_error, mission_id, due, now, watch_id, claim_token),
                )
            return True

    def _folder_watch_record(self, row: sqlite3.Row, *, include_state: bool = True) -> dict[str, Any]:
        result: dict[str, Any] = {
            "id": str(row["id"]),
            "source_mission_id": row["source_mission_id"],
            "status": str(row["status"]),
            "config": json.loads(self._cipher.unprotect(row["config"]).decode("utf-8")),
            "next_scan_at": str(row["next_scan_at"]),
            "attempts": int(row["attempts"]),
            "last_mission_id": row["last_mission_id"],
            "last_error": json.loads(self._cipher.unprotect(row["last_error"]).decode("utf-8")) if row["last_error"] else None,
        }
        if include_state:
            result["snapshot"] = json.loads(self._cipher.unprotect(row["snapshot"]).decode("utf-8"))
            result["pending"] = json.loads(self._cipher.unprotect(row["pending_changes"]).decode("utf-8")) if row["pending_changes"] else None
            result["claim_token"] = row["claim_token"]
        return result

    def delete_user_memory(self, memory_id: int, expected_revision: int | None = None) -> bool:
        if isinstance(memory_id, bool) or not isinstance(memory_id, int) or memory_id < 1:
            raise ValueError("Memory ID must be a positive integer.")
        if expected_revision is not None and (
            isinstance(expected_revision, bool) or not isinstance(expected_revision, int) or expected_revision < 1
        ):
            raise ValueError("Expected memory revision must be a positive integer.")
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if expected_revision is None:
                cursor = self._db.execute("DELETE FROM user_memories WHERE id=?", (memory_id,))
            else:
                cursor = self._db.execute(
                    "DELETE FROM user_memories WHERE id=? AND revision=?", (memory_id, expected_revision)
                )
        self._checkpoint_wal()
        return cursor.rowcount == 1

    def _decode_user_memory_row(self, row: sqlite3.Row) -> dict[str, Any]:
        try:
            payload = json.loads(self._cipher.unprotect(row["payload"]).decode("utf-8"))
        except (UnicodeError, json.JSONDecodeError, StorageError) as exc:
            raise StorageError("A saved user memory is unreadable or malformed.") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("title"), str) or not isinstance(payload.get("content"), str):
            raise StorageError("A saved user memory is malformed.")
        tags = payload.get("tags", [])
        if not isinstance(tags, list) or any(not isinstance(tag, str) for tag in tags):
            raise StorageError("A saved user memory has malformed tags.")
        return {
            "id": int(row["id"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
            "revision": int(row["revision"]),
            "title": payload["title"],
            "content": payload["content"],
            "tags": tags,
        }

    def reserve_mission_model_call(
        self,
        mission_id: str,
        actor: str,
        input_estimate: int,
        output_limit: int,
        max_tokens: int,
        max_requests: int,
    ) -> dict[str, Any]:
        values = {
            "input_estimate": input_estimate,
            "output_limit": output_limit,
            "max_tokens": max_tokens,
            "max_requests": max_requests,
        }
        for name, value in values.items():
            if isinstance(value, bool) or not isinstance(value, int) or value < (1 if name != "input_estimate" else 0):
                raise ValueError(f"{name} must be a valid non-negative integer.")
        if not isinstance(actor, str) or not actor or len(actor) > 100:
            raise ValueError("Model call actor must be non-empty text no longer than 100 characters.")

        reserve = max(1, input_estimate) + output_limit
        call_id = uuid4().hex
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            if not self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone():
                raise StorageError(f"Mission {mission_id!r} was not found.")
            totals = self._db.execute(
                "SELECT COUNT(*) AS requests, "
                "COALESCE(SUM(CASE WHEN status='settled' THEN actual_tokens ELSE reserved_tokens END), 0) AS accounted "
                "FROM mission_model_calls WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
            requests = int(totals["requests"])
            accounted = int(totals["accounted"])
            if requests >= max_requests:
                raise ModelBudgetExceeded(
                    f"Mission model-request allowance is exhausted ({requests}/{max_requests}); "
                    "no additional provider request was sent. Raise max_mission_model_requests to continue."
                )
            if accounted + reserve > max_tokens:
                available = max(0, max_tokens - accounted)
                raise ModelBudgetExceeded(
                    f"Mission model-token allowance would be exceeded: this request reserves about {reserve:,} tokens, "
                    f"with {available:,} of {max_tokens:,} remaining; no provider request was sent. "
                    "Raise max_mission_model_tokens to continue."
                )
            self._db.execute(
                "INSERT INTO mission_model_calls(id, mission_id, actor, input_estimate, output_limit, reserved_tokens, status, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?, 'reserved', ?)",
                (call_id, mission_id, actor, input_estimate, output_limit, reserve, now),
            )
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    mission_id,
                    now,
                    "model_request_reserved",
                    self._cipher.protect(_json_bytes({
                        "call_id": call_id,
                        "actor": actor,
                        "estimated_input_tokens": input_estimate,
                        "max_output_tokens": output_limit,
                        "reserved_tokens": reserve,
                    })),
                ),
            )
        return {"call_id": call_id, "reserved_tokens": reserve, "accounted_tokens": accounted + reserve}

    def settle_mission_model_call(self, call_id: str, usage: dict[str, Any] | None) -> dict[str, Any]:
        reported_tokens: int | None = None
        if isinstance(usage, dict):
            input_tokens = usage.get("input_tokens")
            output_tokens = usage.get("output_tokens")
            if (
                isinstance(input_tokens, int)
                and not isinstance(input_tokens, bool)
                and input_tokens >= 0
                and isinstance(output_tokens, int)
                and not isinstance(output_tokens, bool)
                and output_tokens >= 0
                and input_tokens + output_tokens > 0
            ):
                reported_tokens = input_tokens + output_tokens

        now = _utc_now()
        with self._lock, self._db:
            self._db.execute("BEGIN IMMEDIATE")
            row = self._db.execute(
                "SELECT mission_id, reserved_tokens, actual_tokens, usage_reported, status "
                "FROM mission_model_calls WHERE id=?",
                (call_id,),
            ).fetchone()
            if not row:
                raise StorageError(f"Model call reservation {call_id!r} was not found.")
            if row["status"] == "settled":
                actual = int(row["actual_tokens"])
                return {"actual_tokens": actual, "usage_reported": bool(row["usage_reported"])}
            actual = reported_tokens if reported_tokens is not None else int(row["reserved_tokens"])
            self._db.execute(
                "UPDATE mission_model_calls SET actual_tokens=?, usage_reported=?, status='settled' WHERE id=?",
                (actual, int(reported_tokens is not None), call_id),
            )
            totals = self._db.execute(
                "SELECT COALESCE(SUM(CASE WHEN status='settled' THEN actual_tokens ELSE reserved_tokens END), 0) AS accounted "
                "FROM mission_model_calls WHERE mission_id=?",
                (row["mission_id"],),
            ).fetchone()
            self._db.execute(
                "INSERT INTO mission_events(mission_id, created_at, kind, details) VALUES (?, ?, ?, ?)",
                (
                    row["mission_id"],
                    now,
                    "model_request_settled",
                    self._cipher.protect(_json_bytes({
                        "call_id": call_id,
                        "actual_tokens": actual,
                        "usage_reported": reported_tokens is not None,
                        "accounted_tokens": int(totals["accounted"]),
                        "over_reserved": actual > int(row["reserved_tokens"]),
                    })),
                ),
            )
        return {"actual_tokens": actual, "usage_reported": reported_tokens is not None}

    def get_mission_model_budget(self, mission_id: str, max_tokens: int, max_requests: int) -> dict[str, int]:
        if isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or max_tokens < 1:
            raise ValueError("max_tokens must be a positive integer.")
        if isinstance(max_requests, bool) or not isinstance(max_requests, int) or max_requests < 1:
            raise ValueError("max_requests must be a positive integer.")
        with self._lock:
            if not self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone():
                raise StorageError(f"Mission {mission_id!r} was not found.")
            row = self._db.execute(
                "SELECT COUNT(*) AS requests, "
                "COALESCE(SUM(CASE WHEN status='settled' THEN actual_tokens ELSE reserved_tokens END), 0) AS accounted, "
                "COALESCE(SUM(CASE WHEN status='reserved' THEN reserved_tokens ELSE 0 END), 0) AS reserved "
                "FROM mission_model_calls WHERE mission_id=?",
                (mission_id,),
            ).fetchone()
        requests = int(row["requests"])
        accounted = int(row["accounted"])
        return {
            "requests": requests,
            "max_requests": max_requests,
            "remaining_requests": max(0, max_requests - requests),
            "accounted_tokens": accounted,
            "reserved_tokens": int(row["reserved"]),
            "max_tokens": max_tokens,
            "remaining_tokens": max(0, max_tokens - accounted),
        }

    def save_agent_worker_checkpoint(
        self,
        mission_id: str,
        worker_key: str,
        status: str,
        checkpoint: dict[str, Any],
    ) -> None:
        if not isinstance(worker_key, str) or len(worker_key) != 64 or any(
            character not in "0123456789abcdef" for character in worker_key
        ):
            raise ValueError("worker_key must be a lowercase SHA-256 digest.")
        if status not in {"running", "completed", "failed"}:
            raise ValueError("Worker checkpoint status must be running, completed, or failed.")
        # Compress before protecting: transcripts may contain repeated tool schema and
        # read results, and the checkpoint table should not amplify that storage cost.
        payload = self._cipher.protect(zlib.compress(_json_bytes(checkpoint), level=3))
        with self._lock, self._db:
            if not self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone():
                raise StorageError(f"Mission {mission_id!r} was not found.")
            self._db.execute(
                "INSERT INTO agent_worker_checkpoints(mission_id, worker_key, status, checkpoint, updated_at) "
                "VALUES (?, ?, ?, ?, ?) ON CONFLICT(mission_id, worker_key) DO UPDATE SET "
                "status=excluded.status, checkpoint=excluded.checkpoint, updated_at=excluded.updated_at",
                (mission_id, worker_key, status, payload, _utc_now()),
            )

    def load_agent_worker_checkpoint(self, mission_id: str, worker_key: str) -> dict[str, Any] | None:
        if not isinstance(worker_key, str) or len(worker_key) != 64 or any(
            character not in "0123456789abcdef" for character in worker_key
        ):
            raise ValueError("worker_key must be a lowercase SHA-256 digest.")
        with self._lock:
            row = self._db.execute(
                "SELECT status, checkpoint FROM agent_worker_checkpoints WHERE mission_id=? AND worker_key=?",
                (mission_id, worker_key),
            ).fetchone()
        if not row:
            return None
        try:
            checkpoint = json.loads(zlib.decompress(self._cipher.unprotect(row["checkpoint"])).decode("utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError, zlib.error) as exc:
            raise StorageError("A saved agent worker checkpoint is unreadable.") from exc
        if not isinstance(checkpoint, dict):
            raise StorageError("A saved agent worker checkpoint has an invalid shape.")
        return {"status": row["status"], "checkpoint": checkpoint}

    def begin_file_operation(self, mission_id: str, action: str, details: dict[str, Any]) -> str:
        if action not in {"copy", "move", "edit"}:
            raise ValueError(f"Unsupported file operation: {action}")
        operation_id = uuid4().hex
        now = _utc_now()
        with self._lock, self._db:
            self._db.execute(
                "INSERT INTO file_operations(id, mission_id, action, payload, status, created_at, updated_at) "
                "VALUES (?, ?, ?, ?, 'running', ?, ?)",
                (operation_id, mission_id, action, self._cipher.protect(_json_bytes(details)), now, now),
            )
        return operation_id

    def update_file_operation(self, operation_id: str, status: str, updates: dict[str, Any] | None = None) -> None:
        if status not in {"running", "complete", "failed", "undoing", "undone"}:
            raise ValueError(f"Unsupported file operation status: {status}")
        with self._lock, self._db:
            row = self._db.execute("SELECT payload FROM file_operations WHERE id=?", (operation_id,)).fetchone()
            if not row:
                raise StorageError(f"File operation {operation_id!r} was not found.")
            details = json.loads(self._cipher.unprotect(row["payload"]).decode("utf-8"))
            if updates:
                details.update(updates)
            self._db.execute(
                "UPDATE file_operations SET payload=?, status=?, updated_at=? WHERE id=?",
                (self._cipher.protect(_json_bytes(details)), status, _utc_now(), operation_id),
            )

    def get_file_operation(self, operation_id: str) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT * FROM file_operations WHERE id=?", (operation_id,)).fetchone()
        if not row:
            return None
        return {
            "id": str(row["id"]),
            "mission_id": str(row["mission_id"]),
            "action": str(row["action"]),
            "details": json.loads(self._cipher.unprotect(row["payload"]).decode("utf-8")),
            "status": str(row["status"]),
            "created_at": str(row["created_at"]),
            "updated_at": str(row["updated_at"]),
        }

    def list_file_operations(self, limit: int = 20) -> list[dict[str, Any]]:
        bounded_limit = max(1, min(int(limit), 100))
        with self._lock:
            rows = self._db.execute(
                "SELECT id, mission_id, action, payload, status, created_at, updated_at "
                "FROM file_operations ORDER BY created_at DESC, rowid DESC LIMIT ?",
                (bounded_limit,),
            ).fetchall()
        return [
            {
                "id": str(row["id"]),
                "mission_id": str(row["mission_id"]),
                "action": str(row["action"]),
                "details": json.loads(self._cipher.unprotect(row["payload"]).decode("utf-8")),
                "status": str(row["status"]),
                "created_at": str(row["created_at"]),
                "updated_at": str(row["updated_at"]),
            }
            for row in rows
        ]

    def begin_index_generation(self) -> int:
        with self._lock, self._db:
            row = self._db.execute("SELECT COALESCE(MAX(generation), 0) + 1 AS next FROM files").fetchone()
            return int(row["next"])

    def upsert_indexed_file(
        self, path: Path, root: Path, size: int, mtime_ns: int, content: str, generation: int
    ) -> bool:
        return bool(self.upsert_indexed_files([(path, root, size, mtime_ns, content, generation)]))

    def index_signature_matches(self, path: Path, size: int, mtime_ns: int) -> bool:
        normalized_path = _normalized_index_path(path)
        with self._lock:
            row = self._db.execute(
                "SELECT size, mtime_ns FROM files WHERE path=?", (normalized_path,)
            ).fetchone()
        return bool(row and row["size"] == size and row["mtime_ns"] == mtime_ns)

    def matching_index_signatures(self, files: list[tuple[Path, int, int]]) -> set[str]:
        """Find unchanged files with bounded batch queries instead of one query per path."""
        normalized = [(_normalized_index_path(path), size, mtime_ns) for path, size, mtime_ns in files]
        if not normalized:
            return set()
        matches: set[str] = set()
        with self._lock:
            for offset in range(0, len(normalized), 256):
                batch = normalized[offset : offset + 256]
                paths = [item[0] for item in batch]
                placeholders = ",".join("?" for _ in paths)
                rows = self._db.execute(
                    f"SELECT path, size, mtime_ns FROM files WHERE path IN ({placeholders})", paths
                ).fetchall()
                expected = {path: (size, mtime_ns) for path, size, mtime_ns in batch}
                matches.update(
                    str(row["path"])
                    for row in rows
                    if expected.get(str(row["path"])) == (row["size"], row["mtime_ns"])
                )
        return matches

    def file_index_status(self) -> dict[str, Any]:
        """Return a consistent local snapshot of indexed paths, text, bytes, and roots."""
        with self._lock:
            rows = self._db.execute(
                "SELECT root, COUNT(*) AS files, COALESCE(SUM(size), 0) AS bytes, "
                "COALESCE(SUM(CASE WHEN content <> '' THEN 1 ELSE 0 END), 0) AS searchable, "
                "MAX(indexed_at) AS last_indexed_at FROM files GROUP BY root ORDER BY root"
            ).fetchall()
        roots = [
            {
                "path": row["root"],
                "indexed_files": int(row["files"]),
                "indexed_bytes": int(row["bytes"]),
                "searchable_files": int(row["searchable"]),
                "last_indexed_at": row["last_indexed_at"],
            }
            for row in rows
        ]
        return {
            "indexed_files": sum(root["indexed_files"] for root in roots),
            "indexed_bytes": sum(root["indexed_bytes"] for root in roots),
            "searchable_files": sum(root["searchable_files"] for root in roots),
            "last_indexed_at": max(
                (root["last_indexed_at"] for root in roots if root["last_indexed_at"]),
                default=None,
            ),
            "roots": roots,
        }

    def upsert_indexed_files(
        self,
        records: list[tuple[Path, Path, int, int, str | None, int]],
    ) -> int:
        """Apply an index batch in one SQLite transaction; None content preserves a cache hit."""
        if not records:
            return 0
        normalized_records = []
        normalized_roots: dict[str, str] = {}
        for path, root, size, mtime_ns, content, generation in records:
            root_key = os.fspath(root)
            normalized_root = normalized_roots.get(root_key)
            if normalized_root is None:
                normalized_root = _normalized_index_path(root)
                normalized_roots[root_key] = normalized_root
            normalized_records.append((
                _normalized_index_path(path), normalized_root, size, mtime_ns, content, generation,
            ))

        changed = 0
        with self._lock, self._db:
            prior_by_path: dict[str, dict[str, Any]] = {}
            for offset in range(0, len(normalized_records), 256):
                batch = normalized_records[offset : offset + 256]
                paths = [item[0] for item in batch]
                placeholders = ",".join("?" for _ in paths)
                rows = self._db.execute(
                    f"SELECT id, path, size, mtime_ns FROM files WHERE path IN ({placeholders})", paths
                ).fetchall()
                prior_by_path.update({str(row["path"]): dict(row) for row in rows})

            for normalized_path, normalized_root, size, mtime_ns, content, generation in normalized_records:
                prior = prior_by_path.get(normalized_path)
                now = _utc_now()
                if prior and prior["size"] == size and prior["mtime_ns"] == mtime_ns:
                    self._db.execute(
                        "UPDATE files SET root=?, generation=?, indexed_at=? WHERE id=?",
                        (normalized_root, generation, now, prior["id"]),
                    )
                    continue
                indexed_content = content or ""
                if prior:
                    file_id = int(prior["id"])
                    if self.has_fts:
                        self._db.execute("DELETE FROM file_fts WHERE rowid=?", (file_id,))
                    self._db.execute(
                        "UPDATE files SET root=?, size=?, mtime_ns=?, content=?, generation=?, indexed_at=? WHERE id=?",
                        (normalized_root, size, mtime_ns, indexed_content, generation, now, file_id),
                    )
                    prior_by_path[normalized_path] = {
                        "id": file_id, "path": normalized_path, "size": size, "mtime_ns": mtime_ns,
                    }
                else:
                    cursor = self._db.execute(
                        "INSERT INTO files(path, root, size, mtime_ns, content, generation, indexed_at) "
                        "VALUES (?, ?, ?, ?, ?, ?, ?)",
                        (normalized_path, normalized_root, size, mtime_ns, indexed_content, generation, now),
                    )
                    file_id = int(cursor.lastrowid)
                    prior_by_path[normalized_path] = {
                        "id": file_id, "path": normalized_path, "size": size, "mtime_ns": mtime_ns,
                    }
                if self.has_fts:
                    self._db.execute(
                        "INSERT INTO file_fts(rowid, path, content) VALUES (?, ?, ?)",
                        (file_id, normalized_path, indexed_content),
                    )
                changed += 1
        return changed

    def finish_index_generation(self, root: Path, generation: int) -> int:
        normalized_root = os.path.normcase(str(root.resolve()))
        with self._lock, self._db:
            stale = self._db.execute(
                "SELECT id FROM files WHERE root=? AND generation<>?", (normalized_root, generation)
            ).fetchall()
            for row in stale:
                if self.has_fts:
                    self._db.execute("DELETE FROM file_fts WHERE rowid=?", (row["id"],))
            self._db.execute(
                "DELETE FROM files WHERE root=? AND generation<>?", (normalized_root, generation)
            )
        return len(stale)

    def remove_index_root(self, root: Path) -> int:
        normalized_root = os.path.normcase(str(root.resolve()))
        with self._lock, self._db:
            rows = self._db.execute("SELECT id FROM files WHERE root=?", (normalized_root,)).fetchall()
            if self.has_fts:
                for row in rows:
                    self._db.execute("DELETE FROM file_fts WHERE rowid=?", (row["id"],))
            self._db.execute("DELETE FROM files WHERE root=?", (normalized_root,))
        self._checkpoint_wal()
        return len(rows)

    def clear_file_index(self) -> int:
        with self._lock, self._db:
            count = int(self._db.execute("SELECT COUNT(*) FROM files").fetchone()[0])
            if self.has_fts:
                self._db.execute("DELETE FROM file_fts")
            self._db.execute("DELETE FROM files")
        self._checkpoint_wal()
        return count

    def search_files(
        self,
        query: str | None,
        limit: int = 12,
        roots: tuple[Path, ...] | None = None,
        excluded_directories: tuple[str, ...] = (),
        extensions: tuple[str, ...] = (),
        modified_after_ns: int | None = None,
        modified_before_ns: int | None = None,
    ) -> list[dict[str, Any]]:
        terms = [part for part in (query or "").split() if part][:12]
        if not terms and not extensions and modified_after_ns is None and modified_before_ns is None:
            return []
        root_conditions: list[str] = []
        root_values: list[str] = []
        if roots is not None:
            for root in roots:
                root_text = os.path.normcase(str(root.resolve()))
                normalized = root_text.rstrip("\\/") or root_text[:1]
                prefix = normalized if normalized.endswith(os.sep) else normalized + os.sep
                escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                root_conditions.append("(lower(f.path)=? OR lower(f.path) LIKE ? ESCAPE '\\')")
                escaped_prefix = prefix.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
                root_values.extend([normalized, escaped_prefix + "%"])
            if not root_conditions:
                return []
        filters: list[str] = []
        filter_values: list[Any] = []
        if root_conditions:
            filters.append("(" + " OR ".join(root_conditions) + ")")
            filter_values.extend(root_values)
        separator = os.sep
        for name in excluded_directories:
            component = (separator + name.casefold() + separator)
            escaped_component = component.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
            filters.append("lower(f.path) NOT LIKE ? ESCAPE '\\'")
            filter_values.append("%" + escaped_component + "%")
        if extensions:
            extension_conditions = []
            for extension in extensions:
                normalized = extension.casefold()
                if not normalized.startswith("."):
                    normalized = "." + normalized
                if len(normalized) < 2 or len(normalized) > 13 or not normalized[1:].isalnum():
                    raise ValueError("File extensions must contain 1 to 12 letters or digits, with an optional leading dot.")
                extension_conditions.append("substr(lower(f.path), -?) = ?")
                filter_values.extend([len(normalized), normalized])
            filters.append("(" + " OR ".join(extension_conditions) + ")")
        if modified_after_ns is not None:
            filters.append("f.mtime_ns > ?")
            filter_values.append(modified_after_ns)
        if modified_before_ns is not None:
            filters.append("f.mtime_ns < ?")
            filter_values.append(modified_before_ns)
        scoped_sql = (" AND " + " AND ".join(filters)) if filters else ""
        path_conditions = ["lower(f.path) LIKE ? ESCAPE '\\'" for _ in terms]
        path_values = [
            "%" + term.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for term in terms
        ]
        keyword_path_sql = " AND ".join(path_conditions)
        with self._lock:
            if terms and self.has_fts:
                match = " AND ".join('"' + term.replace('"', '""') + '"*' for term in terms)
                try:
                    rows = self._db.execute(
                        "SELECT f.path, f.size, f.mtime_ns, "
                        "CASE WHEN snippet(file_fts, 1, '[', ']', ' … ', 12) = '' THEN substr(f.content, 1, 240) "
                        "ELSE snippet(file_fts, 1, '[', ']', ' … ', 12) END AS excerpt "
                        "FROM file_fts JOIN files f ON f.id=file_fts.rowid "
                        "WHERE (file_fts MATCH ? OR (" + keyword_path_sql + "))" + scoped_sql + " ORDER BY rank LIMIT ?",
                        (match, *path_values, *filter_values, limit),
                    ).fetchall()
                except sqlite3.OperationalError:
                    rows = self._search_files_fallback(terms, keyword_path_sql, path_values, scoped_sql, filter_values, limit)
            elif terms:
                rows = self._search_files_fallback(terms, keyword_path_sql, path_values, scoped_sql, filter_values, limit)
            else:
                rows = self._db.execute(
                    "SELECT f.path, f.size, f.mtime_ns, '' AS excerpt FROM files f WHERE 1=1" + scoped_sql +
                    " ORDER BY f.mtime_ns DESC LIMIT ?",
                    (*filter_values, limit),
                ).fetchall()
        return [dict(row) for row in rows]

    def _search_files_fallback(
        self,
        terms: list[str],
        keyword_path_sql: str,
        path_values: list[str],
        scoped_sql: str,
        filter_values: list[Any],
        limit: int,
    ) -> list[sqlite3.Row]:
        content_conditions = ["lower(f.content) LIKE ? ESCAPE '\\'" for _ in terms]
        content_values = [
            "%" + term.casefold().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
            for term in terms
        ]
        return self._db.execute(
            "SELECT f.path, f.size, f.mtime_ns, substr(f.content, 1, 240) AS excerpt FROM files f WHERE ((" +
            keyword_path_sql + ") OR (" + " AND ".join(content_conditions) + "))" + scoped_sql +
            " ORDER BY f.mtime_ns DESC LIMIT ?",
            (*path_values, *content_values, *filter_values, limit),
        ).fetchall()

    def indexed_file(self, path: Path) -> dict[str, Any] | None:
        with self._lock:
            row = self._db.execute("SELECT path, root, size, mtime_ns, content FROM files WHERE path=?", (os.path.normcase(str(path.resolve())),)).fetchone()
        return dict(row) if row else None

    def delete_mission(self, mission_id: str) -> bool:
        with self._lock:
            exists = self._db.execute("SELECT 1 FROM missions WHERE id=?", (mission_id,)).fetchone()
        if not exists:
            return False
        with self.acquire_mission_run_lock(mission_id):
            with self._lock, self._db:
                cursor = self._db.execute("DELETE FROM missions WHERE id=?", (mission_id,))
            self._checkpoint_wal()
            return cursor.rowcount > 0

    def _checkpoint_wal(self) -> None:
        with self._lock:
            try:
                self._db.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchall()
            except sqlite3.OperationalError:
                pass

    def close(self) -> None:
        with self._lock:
            self._db.close()


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def _validated_user_memory_payload(
    title: str,
    content: str,
    tags: list[str] | tuple[str, ...],
) -> dict[str, Any]:
    if not isinstance(title, str) or not title.strip() or len(title.strip()) > 160:
        raise ValueError("A memory title must contain 1 to 160 characters.")
    if not isinstance(content, str) or not content.strip() or len(content.strip()) > MAX_USER_MEMORY_CONTENT_CHARS:
        raise ValueError(f"Memory text must contain 1 to {MAX_USER_MEMORY_CONTENT_CHARS} characters.")
    if not isinstance(tags, (list, tuple)) or len(tags) > MAX_USER_MEMORY_TAGS:
        raise ValueError(f"A memory can have at most {MAX_USER_MEMORY_TAGS} tags.")
    normalized_tags: list[str] = []
    seen: set[str] = set()
    for tag in tags:
        if not isinstance(tag, str) or not tag.strip() or len(tag.strip()) > 40:
            raise ValueError("Memory tags must contain 1 to 40 characters.")
        clean_tag = tag.strip()
        if clean_tag.casefold() not in seen:
            seen.add(clean_tag.casefold())
            normalized_tags.append(clean_tag)
    clean_title = title.strip()
    clean_content = content.strip()
    if _USER_MEMORY_SECRET_RE.search("\n".join([clean_title, clean_content, *normalized_tags])):
        raise ValueError("Jarvis will not save text that looks like a credential, private key, or authentication code.")
    return {"title": clean_title, "content": clean_content, "tags": normalized_tags}


def _validate_tool_effect_identity(
    mission_id: str,
    actor: str,
    call_id: str,
    tool: str,
    sensitivity: str,
    arguments_sha256: str,
) -> None:
    _validate_tool_effect_key(mission_id, actor, call_id, arguments_sha256)
    for label, value, maximum in (
        ("Tool name", tool, 180),
        ("Tool sensitivity", sensitivity, 80),
    ):
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise ValueError(f"{label} must be non-empty text no longer than {maximum} characters.")


def _validate_tool_effect_key(mission_id: str, actor: str, call_id: str, arguments_sha256: str) -> None:
    _validate_tool_effect_actor_call(mission_id, actor, call_id)
    if (
        not isinstance(arguments_sha256, str)
        or len(arguments_sha256) != 64
        or any(character not in "0123456789abcdef" for character in arguments_sha256)
    ):
        raise ValueError("Tool argument fingerprints must be lowercase SHA-256 hex digests.")


def _validate_tool_effect_actor_call(mission_id: str, actor: str, call_id: str) -> None:
    for label, value, maximum in (
        ("Mission ID", mission_id, 80),
        ("Tool actor", actor, 120),
        ("Tool call ID", call_id, 240),
    ):
        if not isinstance(value, str) or not value or len(value) > maximum:
            raise ValueError(f"{label} must be non-empty text no longer than {maximum} characters.")


def _tool_effect_event_details(row: sqlite3.Row) -> dict[str, Any]:
    return {
        "actor": str(row["actor"]),
        "call_id": str(row["call_id"]),
        "tool": str(row["tool"]),
        "sensitivity": str(row["sensitivity"]),
        "arguments_sha256": str(row["arguments_sha256"]),
    }


def _parse_schedule_time(value: str) -> datetime:
    if not isinstance(value, str):
        raise ValueError("Schedule timestamps must be ISO 8601 text with a timezone.")
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError as exc:
        raise ValueError("Schedule timestamps must be valid ISO 8601 values.") from exc
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        raise ValueError("Schedule timestamps must include a timezone, such as +05:30 or Z.")
    return parsed


def _normalize_utc_timestamp(value: str) -> str:
    return _parse_schedule_time(value).astimezone(timezone.utc).replace(microsecond=0).isoformat(timespec="seconds")


def _normalize_schedule_due_at(value: str) -> str:
    due_at = _parse_schedule_time(value).astimezone(timezone.utc).replace(microsecond=0)
    now = datetime.now(timezone.utc).replace(microsecond=0)
    if due_at <= now + timedelta(seconds=5):
        raise ValueError("Scheduled continuations must be at least 5 seconds in the future.")
    if due_at > now + timedelta(days=365):
        raise ValueError("Scheduled continuations cannot be more than 365 days away.")
    return due_at.replace(microsecond=0).isoformat(timespec="seconds")


def _validate_acyclic_plan(steps: list[dict[str, Any]]) -> None:
    dependencies = {step["id"]: set(step["depends_on"]) for step in steps}
    visiting: set[str] = set()
    visited: set[str] = set()

    def visit(step_id: str) -> None:
        if step_id in visiting:
            raise ValueError("Mission plan dependencies must not contain a cycle.")
        if step_id in visited:
            return
        visiting.add(step_id)
        for dependency in dependencies[step_id]:
            visit(dependency)
        visiting.remove(step_id)
        visited.add(step_id)

    for step_id in dependencies:
        visit(step_id)


def _json_bytes(value: Any) -> bytes:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def _merge_folder_watch_changes(
    pending: dict[str, Any] | None,
    incoming: list[dict[str, str]],
    *,
    maximum: int = 250,
) -> dict[str, Any]:
    previous = pending.get("changes", []) if isinstance(pending, dict) else []
    statuses: dict[str, str] = {}
    for item in previous:
        if isinstance(item, dict) and isinstance(item.get("path"), str) and item.get("kind") in {"added", "modified", "deleted"}:
            statuses[item["path"]] = item["kind"]
    for item in incoming:
        path = item.get("path")
        kind = item.get("kind")
        if not isinstance(path, str) or kind not in {"added", "modified", "deleted"}:
            continue
        old = statuses.get(path)
        if old == "added" and kind == "deleted":
            statuses.pop(path, None)
        elif old == "deleted" and kind == "added":
            statuses[path] = "modified"
        elif old == "added":
            statuses[path] = "added"
        else:
            statuses[path] = kind
    ordered = [{"path": path, "kind": statuses[path]} for path in sorted(statuses, key=str.casefold)]
    omitted_before = int(pending.get("omitted_count", 0)) if isinstance(pending, dict) else 0
    omitted_now = max(0, len(ordered) - maximum)
    return {
        "changes": ordered[:maximum],
        "omitted_count": omitted_before + omitted_now,
    }


def _validate_folder_watch_snapshot(snapshot: Any) -> None:
    if not isinstance(snapshot, dict) or snapshot.get("version") != 1:
        raise ValueError("A supported folder snapshot is required.")
    files = snapshot.get("files")
    if not isinstance(files, dict) or len(files) > MAX_FOLDER_WATCH_FILES:
        raise ValueError(f"Folder snapshots must contain at most {MAX_FOLDER_WATCH_FILES} direct files.")
    for name, metadata in files.items():
        if (
            not isinstance(name, str)
            or not name
            or len(name) > 255
            or name in {".", ".."}
            or "/" in name
            or "\\" in name
            or not isinstance(metadata, dict)
            or type(metadata.get("size_bytes")) is not int
            or metadata["size_bytes"] < 0
            or type(metadata.get("modified_ns")) is not int
        ):
            raise ValueError("Folder snapshots must contain valid direct-file metadata.")


def _messages_for_storage(messages: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Redact saved-memory payloads while keeping resumable tool-call structure."""
    memory_calls: dict[str, str] = {}
    for message in messages:
        if message.get("role") != "assistant":
            continue
        for call in message.get("tool_calls", []) or []:
            if not isinstance(call, dict):
                continue
            function = call.get("function", {})
            if isinstance(function, dict) and str(function.get("name", "")).startswith("memory."):
                call_id = str(call.get("id", ""))
                if call_id:
                    memory_calls[call_id] = str(function["name"])
    has_memory_messages = bool(memory_calls) or any(
        message.get("role") == "tool" and str(message.get("name", "")).startswith("memory.")
        for message in messages
    )
    if not has_memory_messages:
        return messages

    persisted: list[dict[str, Any]] = []
    for message in messages:
        calls = message.get("tool_calls")
        if message.get("role") == "tool" and (
            str(message.get("tool_call_id", "")) in memory_calls
            or str(message.get("name", "")).startswith("memory.")
        ):
            saved_message = dict(message)
            tool_name = str(message.get("name", "")) or memory_calls.get(str(message.get("tool_call_id", "")), "")
            saved_message["content"] = _redacted_memory_tool_result(tool_name, str(message.get("content", "")))
            persisted.append(saved_message)
            continue
        if message.get("role") != "assistant" or not isinstance(calls, list):
            persisted.append(message)
            continue
        redacted_calls = []
        changed = False
        for call in calls:
            if not isinstance(call, dict):
                redacted_calls.append(call)
                continue
            function = call.get("function", {})
            if not isinstance(function, dict) or not str(function.get("name", "")).startswith("memory."):
                redacted_calls.append(call)
                continue
            safe_call = dict(call)
            safe_function = dict(function)
            safe_function["arguments"] = _redacted_memory_arguments(function.get("arguments"))
            safe_call["function"] = safe_function
            redacted_calls.append(safe_call)
            changed = True
        if not changed:
            persisted.append(message)
            continue
        saved_message = dict(message)
        saved_message["tool_calls"] = redacted_calls
        persisted.append(saved_message)
    return persisted


def _redacted_memory_arguments(raw_arguments: Any) -> str:
    try:
        arguments = json.loads(raw_arguments) if isinstance(raw_arguments, str) else raw_arguments
    except json.JSONDecodeError:
        arguments = {}
    if not isinstance(arguments, dict):
        arguments = {}
    redacted: dict[str, Any] = {}
    for key, value in arguments.items():
        if key in {"memory_id", "expected_revision", "limit"} and isinstance(value, int) and not isinstance(value, bool):
            redacted[key] = value
        elif key == "tags" and isinstance(value, list):
            redacted[key] = []
        elif isinstance(value, str):
            redacted[key] = "[redacted]"
    return json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))


def _redacted_memory_tool_result(tool_name: str, raw_result: str) -> str:
    if tool_name not in {"memory.remember", "memory.replace", "memory.forget"}:
        return json.dumps({
            "status": "omitted",
            "message": "Retrieved memory text is not retained; repeat the lookup with a fresh memory grant.",
        }, ensure_ascii=False, separators=(",", ":"))
    try:
        result = json.loads(raw_result)
    except json.JSONDecodeError:
        result = {}
    if not isinstance(result, dict):
        result = {}
    status = result.get("status")
    if status not in {"saved", "updated", "deleted", "denied", "conflict", "not_found"}:
        status = "failed"
    memory_id = result.get("memory_id")
    if isinstance(memory_id, bool) or not isinstance(memory_id, int) or memory_id < 1:
        memory_id = None
    redacted = {"status": status, "message": "Memory text and arguments are omitted from mission history."}
    if memory_id is not None:
        redacted["memory_id"] = memory_id
    return json.dumps(redacted, ensure_ascii=False, separators=(",", ":"))


def _normalized_index_path(path: Path) -> str:
    # Index traversal already rejects links/reparse points and receives absolute
    # paths, so lexical normalization avoids a filesystem resolution per row.
    return os.path.normcase(os.path.abspath(os.fspath(path)))
