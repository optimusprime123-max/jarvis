from __future__ import annotations

import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from jarvis.config import Settings
from jarvis.privacy import MissionPrivacy, PrivacyError
from jarvis.research import SearchResult
from jarvis.storage import StateStore
from jarvis.tools.files import install_file_tools
from jarvis.tools.registry import ToolContext, ToolRegistry
from jarvis.tools.research import install_research_tools


class FakeSearchBackend:
    name = "test-search"

    def __init__(self, results: list[SearchResult] | None = None, error: Exception | None = None):
        self.results = results or []
        self.error = error
        self.calls: list[tuple[str, int]] = []

    def search(self, query: str, limit: int) -> list[SearchResult]:
        self.calls.append((query, limit))
        if self.error is not None:
            raise self.error
        return self.results[:limit]


class ResearchFabricTests(unittest.TestCase):
    def _settings(self, data_dir: Path, roots: tuple[Path, ...]) -> Settings:
        data_dir.mkdir(parents=True, exist_ok=True)
        return Settings(
            data_dir=data_dir,
            config_file=data_dir / "config.json",
            allowed_roots=roots,
            skills_roots=(),
            excluded_directories=("node_modules", ".git"),
            max_index_file_bytes=2_000_000,
            max_read_bytes=1_000_000,
            max_tool_rounds=12,
            providers={},
            default_provider="local",
        )

    def _index_file(self, store: StateStore, path: Path, root: Path, text: str) -> None:
        generation = store.begin_index_generation()
        store.upsert_indexed_file(path, root, path.stat().st_size, path.stat().st_mtime_ns, text, generation)

    def test_local_search_is_one_normalized_call_and_never_uses_web_backend(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "approved"
            root.mkdir()
            note = root / "project-notes.md"
            note.write_text("Phoenix launch decision: use a local-first workflow.", encoding="utf-8")
            settings = self._settings(base / "data", (root,))
            backend = FakeSearchBackend([SearchResult("Should not run", "https://example.com", "web result")])

            with StateStore(settings.database_path) as store:
                self._index_file(store, note, root, note.read_text(encoding="utf-8"))
                mission_id = store.create_mission("find Phoenix", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, backend)
                install_file_tools(registry)

                schemas = {item["function"]["name"] for item in registry.schemas(context.privacy)}
                self.assertIn("research.search_all", schemas)
                self.assertNotIn("research.search", schemas)

                result = registry.execute(
                    "research.search_all",
                    {"query": "Phoenix", "sources": ["local_files"]},
                    context,
                    lambda *_: self.fail("Read-only search should not ask for approval."),
                )

            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["sources_searched"], ["local_files"])
            self.assertEqual(len(result["hits"]), 1)
            hit = result["hits"][0]
            self.assertEqual(hit["kind"], "local_file")
            self.assertEqual(hit["title"], "project-notes.md")
            self.assertEqual(Path(hit["locator"]).resolve(), note.resolve())
            self.assertEqual(hit["follow_up"], "files.read")
            self.assertIn("may be stale", hit["trust"])
            self.assertEqual(backend.calls, [])

    def test_online_file_and_web_grants_are_independent_and_checked_before_search(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "approved"
            root.mkdir()
            note = root / "private-project.md"
            private_text = "Aurora customer renewal details"
            note.write_text(private_text, encoding="utf-8")
            settings = self._settings(base / "data", (root,))
            backend = FakeSearchBackend([SearchResult("Public result", "https://example.com/docs", "public snippet")])
            privacy = MissionPrivacy("online", prompt_approved_for_cloud=True, web_access_approved=True)

            with StateStore(settings.database_path) as store:
                self._index_file(store, note, root, private_text)
                mission_id = store.create_mission("research", "online", {"locality": "online"}, [])
                context = ToolContext(settings, store, privacy, mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, backend)
                install_file_tools(registry)

                schemas = {item["function"]["name"] for item in registry.schemas(privacy)}
                self.assertIn("research.search_all", schemas)
                self.assertNotIn("files.search", schemas)
                source_choices = next(
                    item["function"]["parameters"]["properties"]["sources"]["items"]["enum"]
                    for item in registry.schemas(privacy)
                    if item["function"]["name"] == "research.search_all"
                )
                self.assertEqual(source_choices, ["web"])

                with patch.object(store, "search_files", wraps=store.search_files) as local_search:
                    with self.assertRaises(PrivacyError):
                        registry.execute(
                            "research.search_all",
                            {"query": "Aurora", "sources": ["local_files", "web"]},
                            context,
                            lambda *_: False,
                        )
                    local_search.assert_not_called()
                self.assertEqual(backend.calls, [])

                result = registry.execute(
                    "research.search_all",
                    {"query": "public product docs", "sources": ["web"]},
                    context,
                    lambda *_: self.fail("Read-only search should not ask for approval."),
                )

            self.assertEqual(result["sources_searched"], ["web"])
            self.assertNotIn(private_text, str(result))
            self.assertNotIn(str(note), str(result))
            self.assertEqual(backend.calls, [("public product docs", 5)])

            files_only = MissionPrivacy("online", prompt_approved_for_cloud=True, files_approved_for_cloud=True)
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("find Aurora locally", "online", {"locality": "online"}, [])
                context = ToolContext(settings, store, files_only, mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, backend)
                schemas = {item["function"]["name"] for item in registry.schemas(files_only)}
                self.assertIn("research.search_all", schemas)
                source_choices = next(
                    item["function"]["parameters"]["properties"]["sources"]["items"]["enum"]
                    for item in registry.schemas(files_only)
                    if item["function"]["name"] == "research.search_all"
                )
                self.assertEqual(source_choices, ["local_files"])
                local_result = registry.execute(
                    "research.search_all",
                    {"local_query": "Aurora", "sources": ["local_files"]},
                    context,
                    lambda *_: self.fail("Read-only search should not ask for approval."),
                )
                with self.assertRaises(PrivacyError):
                    registry.execute(
                        "research.search_all",
                        {"web_query": "Aurora", "sources": ["web"]},
                        context,
                        lambda *_: False,
                    )
            self.assertEqual(local_result["sources_searched"], ["local_files"])
            self.assertEqual(backend.calls, [("public product docs", 5)])

    def test_both_sources_return_tagged_leads_and_web_gets_only_the_query(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "approved"
            root.mkdir()
            note = root / "project.md"
            note.write_text("Aurora release is planned for April.", encoding="utf-8")
            settings = self._settings(base / "data", (root,))
            backend = FakeSearchBackend([SearchResult("Official release notes", "https://example.com/release", "Release date is April.")])
            privacy = MissionPrivacy("local", web_access_approved=True)

            with StateStore(settings.database_path) as store:
                self._index_file(store, note, root, note.read_text(encoding="utf-8"))
                mission_id = store.create_mission("compare Aurora release evidence", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, privacy, mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, backend)

                result = registry.execute(
                    "research.search_all",
                    {
                        "local_query": "Aurora release",
                        "web_query": "Aurora public release date",
                        "sources": ["local_files", "web"],
                        "limit": 4,
                    },
                    context,
                    lambda *_: self.fail("Read-only search should not ask for approval."),
                )

            self.assertEqual(result["status"], "complete")
            self.assertEqual(result["sources_searched"], ["local_files", "web"])
            self.assertEqual({hit["kind"] for hit in result["hits"]}, {"local_file", "public_web"})
            web_hit = next(hit for hit in result["hits"] if hit["kind"] == "public_web")
            self.assertEqual(web_hit["follow_up"], "research.fetch")
            self.assertEqual(backend.calls, [("Aurora public release date", 4)])

    def test_one_search_source_failure_preserves_other_source_results(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            root = base / "approved"
            root.mkdir()
            note = root / "notes.txt"
            note.write_text("Keep the Orion plan local.", encoding="utf-8")
            settings = self._settings(base / "data", (root,))
            backend = FakeSearchBackend(error=TimeoutError("sensitive request detail"))

            with StateStore(settings.database_path) as store:
                self._index_file(store, note, root, note.read_text(encoding="utf-8"))
                mission_id = store.create_mission("find Orion", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local", web_access_approved=True), mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, backend)

                result = registry.execute(
                    "research.search_all",
                    {"query": "Orion", "sources": ["local_files", "web"]},
                    context,
                    lambda *_: self.fail("Read-only search should not ask for approval."),
                )

            self.assertEqual(result["status"], "partial")
            self.assertEqual(result["sources_searched"], ["local_files"])
            self.assertEqual(result["source_errors"], [{"source": "web", "error": "TimeoutError"}])
            self.assertEqual([hit["kind"] for hit in result["hits"]], ["local_file"])
            self.assertNotIn("sensitive request detail", str(result))

    def test_combined_search_is_not_visible_without_any_source_grant(self) -> None:
        registry = ToolRegistry()
        install_research_tools(registry, FakeSearchBackend())
        private_online = MissionPrivacy("online", prompt_approved_for_cloud=True)
        names = {item["function"]["name"] for item in registry.schemas(private_online)}
        self.assertNotIn("research.search_all", names)
        self.assertNotIn("research.search", names)


if __name__ == "__main__":
    unittest.main()
