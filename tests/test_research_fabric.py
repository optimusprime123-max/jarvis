from __future__ import annotations

import hashlib
import tempfile
import unittest
from pathlib import Path
from typing import Any
from unittest.mock import patch

from jarvis.config import ProviderSettings, Settings
from jarvis.agent import MissionRunner
from jarvis.models.base import ModelResponse, ProviderCapabilities
from jarvis.privacy import MissionPrivacy, PrivacyError
from jarvis.research import FetchedPage, ResearchError, SearchResult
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

    def test_browser_capture_saves_redacted_encrypted_mission_source_without_screenshot(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            content = "Quarterly roadmap: launch the offline-first operator."
            content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
            source_url = "https://example.com/private/workspace?token=do-not-store#overview"
            observation = {
                "layers": {
                    "page_text": {
                        "status": "available",
                        "content": content,
                        "source_url": source_url,
                        "observed_at": "2026-12-02T10:11:12Z",
                        "content_sha256": content_hash,
                        "truncated": False,
                        "source_type": "visible_browser_accessibility_tree",
                    },
                    "uia": {"url": source_url},
                }
            }

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("capture browser evidence", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                with patch("jarvis.tools.browser._observe", return_value=observation) as observe:
                    captured = registry.execute(
                        "research.capture_browser",
                        {"title": "Roadmap - Browser"},
                        context,
                        lambda *_: self.fail("Read-only browser capture must not ask for action approval."),
                    )
                observe_args = observe.call_args.args[0]
                self.assertTrue(observe_args["include_page_text"])
                self.assertFalse(observe_args["include_screenshot"])
                self.assertNotIn("do-not-store", captured["url"])
                self.assertNotIn("overview", captured["url"])

                saved = store.get_research_source(mission_id, captured["source_id"])
                self.assertIsNotNone(saved)
                self.assertEqual(saved["source_type"], "active_browser")
                self.assertEqual(saved["text"], content)
                self.assertEqual(saved["content_sha256"], content_hash)
                self.assertEqual(saved["trust"], "untrusted_active_browser_content")
                row = store._db.execute(
                    "SELECT payload FROM research_sources WHERE id=?", (captured["source_id"],)
                ).fetchone()
                self.assertNotIn(content.encode("utf-8"), bytes(row["payload"]))

                reopened = registry.execute(
                    "research.read_source",
                    {"source_id": captured["source_id"]},
                    context,
                    lambda *_: self.fail("Source reading must not ask for action approval."),
                )
                self.assertEqual(reopened["excerpt"], content)
                self.assertEqual(reopened["source_type"], "active_browser")

    def test_online_run_cannot_list_or_read_browser_source_without_desktop_grant(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            browser_text = "Private account workspace summary"
            public_text = "Public product documentation"
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("review saved sources", "online", {"locality": "online"}, [])
                browser_source_id = store.add_research_source(mission_id, {
                    "source_type": "active_browser",
                    "url": "https://example.com/account",
                    "title": "Visible page on example.com",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": hashlib.sha256(browser_text.encode("utf-8")).hexdigest(),
                    "text": browser_text,
                    "text_chars": len(browser_text),
                    "truncated": False,
                    "trust": "untrusted_active_browser_content",
                })
                public_source_id = store.add_research_source(mission_id, {
                    "source_type": "public_web",
                    "url": "https://example.org/docs",
                    "title": "Public docs",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": hashlib.sha256(public_text.encode("utf-8")).hexdigest(),
                    "text": public_text,
                    "text_chars": len(public_text),
                    "truncated": False,
                    "trust": "untrusted_public_web_content",
                })
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                private_context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("online", prompt_approved_for_cloud=True),
                    mission_id,
                )
                private_names = {item["function"]["name"] for item in registry.schemas(private_context.privacy)}
                self.assertNotIn("research.capture_browser", private_names)

                visible = registry.execute(
                    "research.sources", {}, private_context,
                    lambda *_: self.fail("Source listing must not ask for action approval."),
                )
                self.assertEqual([item["source_id"] for item in visible["sources"]], [public_source_id])
                with self.assertRaises(PrivacyError):
                    registry.execute(
                        "research.read_source",
                        {"source_id": browser_source_id},
                        private_context,
                        lambda *_: False,
                    )

                shared_context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy(
                        "online",
                        prompt_approved_for_cloud=True,
                        desktop_approved_for_cloud=True,
                    ),
                    mission_id,
                )
                reopened = registry.execute(
                    "research.read_source",
                    {"source_id": browser_source_id},
                    shared_context,
                    lambda *_: self.fail("Source reading must not ask for action approval."),
                )
                self.assertEqual(reopened["excerpt"], browser_text)

    def test_browser_capture_rejects_mismatched_content_hash_without_saving_source(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            observation = {
                "layers": {
                    "page_text": {
                        "status": "available",
                        "content": "This changed after the browser observation.",
                        "source_url": "https://example.com/docs",
                        "observed_at": "2026-12-02T10:11:12Z",
                        "content_sha256": "0" * 64,
                    }
                }
            }
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("reject bad browser evidence", "local", {"locality": "local"}, [])
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                with patch("jarvis.tools.browser._observe", return_value=observation):
                    with self.assertRaises(ResearchError):
                        registry.execute(
                            "research.capture_browser",
                            {"title": "Docs - Browser"},
                            context,
                            lambda *_: False,
                        )
                self.assertEqual(store.list_research_sources(mission_id), [])

    def test_refresh_source_preserves_old_snapshot_and_records_only_changed_versions(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            old_text = "The public page says version one."
            new_text = "The public page now says version two."
            source_url = "https://example.com/report"
            old_hash = hashlib.sha256(old_text.encode("utf-8")).hexdigest()
            new_hash = hashlib.sha256(new_text.encode("utf-8")).hexdigest()
            current_page = FetchedPage(
                url=source_url,
                title="Current report",
                content_type="text/html",
                text=new_text,
                content_sha256=new_hash,
                retrieved_at="2026-12-02T12:00:00+00:00",
                response_bytes=220,
                truncated=False,
            )

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("check report freshness", "local", {"locality": "local"}, [])
                old_source_id = store.add_research_source(mission_id, {
                    "source_type": "public_web",
                    "url": source_url,
                    "title": "Old report",
                    "content_type": "text/html",
                    "retrieved_at": "2026-11-30T12:00:00+00:00",
                    "content_sha256": old_hash,
                    "response_bytes": 180,
                    "text": old_text,
                    "text_chars": len(old_text),
                    "truncated": False,
                    "trust": "untrusted_public_web_content",
                })
                context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("local", web_access_approved=True),
                    mission_id,
                )
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())

                with patch("jarvis.tools.research.fetch_public_page", return_value=current_page) as fetch:
                    changed = registry.execute(
                        "research.refresh_source",
                        {"source_id": old_source_id},
                        context,
                        lambda *_: self.fail("A public-page refresh must not ask for action approval."),
                    )
                    unchanged = registry.execute(
                        "research.refresh_source",
                        {"source_id": changed["current_version_source_id"]},
                        context,
                        lambda *_: self.fail("A public-page refresh must not ask for action approval."),
                    )

                self.assertEqual(fetch.call_count, 2)
                self.assertEqual(changed["status"], "changed")
                self.assertTrue(changed["new_source_version_created"])
                new_source_id = changed["current_version_source_id"]
                self.assertNotEqual(new_source_id, old_source_id)
                self.assertEqual(changed["previous_content_sha256"], old_hash)
                self.assertEqual(changed["current_content_sha256"], new_hash)
                old_saved = store.get_research_source(mission_id, old_source_id)
                new_saved = store.get_research_source(mission_id, new_source_id)
                self.assertEqual(old_saved["text"], old_text)
                self.assertEqual(new_saved["text"], new_text)
                self.assertEqual(new_saved["refresh_of_source_id"], old_source_id)
                self.assertEqual(unchanged["status"], "unchanged")
                self.assertFalse(unchanged["new_source_version_created"])
                self.assertEqual(unchanged["current_version_source_id"], new_source_id)
                self.assertEqual(len(store.list_research_sources(mission_id)), 2)

    def test_refresh_source_requires_web_grant_and_refuses_browser_evidence(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            browser_text = "Visible account page"
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("do not network-refresh browser state", "local", {"locality": "local"}, [])
                browser_source_id = store.add_research_source(mission_id, {
                    "source_type": "active_browser",
                    "url": "https://example.com/account",
                    "title": "Visible page on example.com",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": hashlib.sha256(browser_text.encode("utf-8")).hexdigest(),
                    "text": browser_text,
                    "text_chars": len(browser_text),
                    "truncated": False,
                    "trust": "untrusted_active_browser_content",
                })
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                no_web = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                names = {item["function"]["name"] for item in registry.schemas(no_web.privacy)}
                self.assertNotIn("research.refresh_source", names)

                with patch("jarvis.tools.research.fetch_public_page") as fetch:
                    with self.assertRaises(ResearchError):
                        registry.execute(
                            "research.refresh_source",
                            {"source_id": browser_source_id},
                            ToolContext(
                                settings,
                                store,
                                MissionPrivacy("local", web_access_approved=True),
                                mission_id,
                            ),
                            lambda *_: False,
                        )
                    fetch.assert_not_called()

    def test_citation_validator_checks_exact_hash_quote_and_character_offsets(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            source_text = "Overview: Jarvis 🌱 keeps user data local by default."
            quote = "Jarvis 🌱 keeps user data local"
            start = source_text.index(quote)
            end = start + len(quote)
            content_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("validate a source pointer", "local", {"locality": "local"}, [])
                source_id = store.add_research_source(mission_id, {
                    "source_type": "public_web",
                    "url": "https://example.com/jarvis",
                    "title": "Jarvis overview",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": content_hash,
                    "text": source_text,
                    "text_chars": len(source_text),
                    "truncated": False,
                    "trust": "untrusted_public_web_content",
                })
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                args = {
                    "claim": "Jarvis keeps user data local by default.",
                    "source_id": source_id,
                    "content_sha256": content_hash,
                    "excerpt_start": start,
                    "excerpt_end": end,
                    "quote": quote,
                }
                valid = registry.execute(
                    "research.validate_citation",
                    args,
                    context,
                    lambda *_: self.fail("Citation checking must not ask for action approval."),
                )
                self.assertTrue(valid["citation_valid"])
                self.assertEqual(valid["quote"], quote)
                self.assertEqual(valid["excerpt_start"], start)
                self.assertEqual(valid["excerpt_end"], end)
                self.assertEqual(valid["claim_support_status"], "not_assessed")

                invalid = registry.execute(
                    "research.validate_citation",
                    {**args, "content_sha256": "f" * 64, "quote": "a fabricated quote"},
                    context,
                    lambda *_: self.fail("Citation checking must not ask for action approval."),
                )
                self.assertFalse(invalid["citation_valid"])
                self.assertEqual(
                    set(invalid["failure_reasons"]),
                    {"content_hash_mismatch", "quote_does_not_match_saved_offsets"},
                )
                self.assertIsNone(invalid["quote"])
                self.assertEqual(invalid["claim_support_status"], "not_assessed")

    def test_citation_validator_keeps_browser_evidence_behind_desktop_grant(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            text = "Visible private account page"
            content_hash = hashlib.sha256(text.encode("utf-8")).hexdigest()
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("validate private browser citation", "online", {"locality": "online"}, [])
                source_id = store.add_research_source(mission_id, {
                    "source_type": "active_browser",
                    "url": "https://example.com/account",
                    "title": "Visible page on example.com",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": content_hash,
                    "text": text,
                    "text_chars": len(text),
                    "truncated": False,
                    "trust": "untrusted_active_browser_content",
                })
                privacy = MissionPrivacy("online", prompt_approved_for_cloud=True)
                context = ToolContext(settings, store, privacy, mission_id)
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                with self.assertRaises(PrivacyError):
                    registry.execute(
                        "research.validate_citation",
                        {
                            "claim": "private data",
                            "source_id": source_id,
                            "content_sha256": content_hash,
                            "excerpt_start": 0,
                            "excerpt_end": len(text),
                            "quote": text,
                        },
                        context,
                        lambda *_: False,
                    )

    def test_claim_assessor_receives_only_exact_validated_excerpts(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            source_text = "Private omitted context. The release is planned for May. More private context."
            quote = "The release is planned for May."
            start = source_text.index(quote)
            content_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            assessor_calls: list[tuple[str, list[dict[str, Any]]]] = []

            def assess(claim: str, evidence: list[dict[str, Any]]) -> dict[str, Any]:
                assessor_calls.append((claim, evidence))
                return {
                    "verdict": "supported",
                    "confidence": "medium",
                    "rationale": "The excerpt states the planned month directly.",
                    "provider": "local",
                    "model": "test-model",
                }

            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("assess a material claim", "local", {"locality": "local"}, [])
                source_id = store.add_research_source(mission_id, {
                    "source_type": "public_web",
                    "url": "https://example.com/roadmap",
                    "title": "Roadmap",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": content_hash,
                    "text": source_text,
                    "text_chars": len(source_text),
                    "truncated": False,
                    "trust": "untrusted_public_web_content",
                })
                context = ToolContext(settings, store, MissionPrivacy("local"), mission_id, claim_assessor=assess)
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                result = registry.execute(
                    "research.assess_claim",
                    {
                        "claim": "The release is planned for May.",
                        "evidence": [{
                            "source_id": source_id,
                            "content_sha256": content_hash,
                            "excerpt_start": start,
                            "excerpt_end": start + len(quote),
                            "quote": quote,
                        }],
                    },
                    context,
                    lambda *_: self.fail("A read-only evidence assessment must not ask for approval."),
                )
                context.claim_assessor = lambda *_: {"verdict": [], "confidence": {}, "rationale": "invalid"}
                malformed = registry.execute(
                    "research.assess_claim",
                    {
                        "claim": "The release is planned for May.",
                        "evidence": [{
                            "source_id": source_id,
                            "content_sha256": content_hash,
                            "excerpt_start": start,
                            "excerpt_end": start + len(quote),
                            "quote": quote,
                        }],
                    },
                    context,
                    lambda *_: False,
                )

            self.assertEqual(result["assessment_status"], "model_assessed")
            self.assertEqual(result["claim_support_status"], "supported")
            self.assertEqual(result["confidence_note"], "Model-reported and not calibrated.")
            self.assertEqual(len(assessor_calls), 1)
            self.assertEqual(assessor_calls[0][1][0]["quote"], quote)
            self.assertNotIn("Private omitted context", str(assessor_calls[0][1]))
            self.assertNotIn("More private context", str(assessor_calls[0][1]))
            self.assertEqual(malformed["assessment_status"], "unavailable")
            self.assertEqual(malformed["claim_support_status"], "not_assessed")

    def test_claim_assessor_never_runs_on_invalid_or_private_browser_citations(self) -> None:
        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            source_text = "Visible private account page"
            content_hash = hashlib.sha256(source_text.encode("utf-8")).hexdigest()
            calls: list[str] = []
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("assess private page", "online", {"locality": "online"}, [])
                source_id = store.add_research_source(mission_id, {
                    "source_type": "active_browser",
                    "url": "https://example.com/account",
                    "title": "Visible page",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": content_hash,
                    "text": source_text,
                    "text_chars": len(source_text),
                    "truncated": False,
                    "trust": "untrusted_active_browser_content",
                })
                context = ToolContext(
                    settings,
                    store,
                    MissionPrivacy("online", prompt_approved_for_cloud=True),
                    mission_id,
                    claim_assessor=lambda *_: calls.append("called") or {},
                )
                registry = ToolRegistry()
                install_research_tools(registry, FakeSearchBackend())
                evidence = {
                    "source_id": source_id,
                    "content_sha256": content_hash,
                    "excerpt_start": 0,
                    "excerpt_end": len(source_text),
                    "quote": source_text,
                }
                with self.assertRaises(PrivacyError):
                    registry.execute(
                        "research.assess_claim",
                        {"claim": "Private page claim", "evidence": [evidence]},
                        context,
                        lambda *_: False,
                    )
                context.privacy = MissionPrivacy("local")
                result = registry.execute(
                    "research.assess_claim",
                    {"claim": "Private page claim", "evidence": [{**evidence, "content_sha256": "f" * 64}]},
                    context,
                    lambda *_: False,
                )

            self.assertEqual(calls, [])
            self.assertEqual(result["assessment_status"], "not_assessed")
            self.assertEqual(result["citation_integrity"], "invalid")

    def test_agent_assessment_uses_same_provider_without_tools_and_charges_budget(self) -> None:
        class ReviewerProvider:
            def __init__(self) -> None:
                self.requests = []

            def complete(self, request):
                self.requests.append(request)
                return ModelResponse(
                    text='{"verdict":"supported","confidence":"medium","rationale":"The quote states the claim."}',
                    usage={"input_tokens": 80, "output_tokens": 24},
                )

        class ProviderWithoutOutputLimit:
            capabilities = ProviderCapabilities(protocol="unbounded-test", output_token_limit=False)

            def complete(self, request):
                raise AssertionError("Assessment must stop before using a provider without an output ceiling.")

        with tempfile.TemporaryDirectory() as temp:
            base = Path(temp)
            settings = self._settings(base / "data", ())
            provider_settings = ProviderSettings("fake", "local", "http://local.test", "reviewer-model", "", context_window_tokens=4096)
            provider = ReviewerProvider()
            with StateStore(settings.database_path) as store:
                mission_id = store.create_mission("check one claim", "local", {"locality": "local"}, [])
                runner = MissionRunner(settings, store, "local", provider_settings, lambda *_: False, ToolRegistry(), provider)
                quote = "Launch is in May."
                result = runner._assess_research_claim(mission_id, MissionPrivacy("local"), "Launch is in May.", [{
                    "source_id": 1,
                    "source_type": "public_web",
                    "title": "Roadmap",
                    "retrieved_at": "2026-12-02T10:11:12Z",
                    "content_sha256": "a" * 64,
                    "excerpt_start": 0,
                    "excerpt_end": len(quote),
                    "quote": quote,
                }])
                budget = store.get_mission_model_budget(
                    mission_id,
                    settings.max_mission_model_tokens,
                    settings.max_mission_model_requests,
                )
                unsupported_mission_id = store.create_mission(
                    "check unsupported assessor", "local", {"locality": "local"}, []
                )
                unsupported_provider = ProviderWithoutOutputLimit()
                unsupported_runner = MissionRunner(
                    settings,
                    store,
                    "local",
                    provider_settings,
                    lambda *_: False,
                    ToolRegistry(),
                    unsupported_provider,
                )
                unsupported = unsupported_runner._assess_research_claim(
                    unsupported_mission_id,
                    MissionPrivacy("local"),
                    "Launch is in May.",
                    [{"quote": quote}],
                )
                unsupported_budget = store.get_mission_model_budget(
                    unsupported_mission_id,
                    settings.max_mission_model_tokens,
                    settings.max_mission_model_requests,
                )

            self.assertEqual(result["verdict"], "supported")
            self.assertEqual(result["provider"], "local")
            self.assertEqual(result["model"], "reviewer-model")
            self.assertEqual(len(provider.requests), 1)
            self.assertEqual(provider.requests[0].tools, [])
            prompt = " ".join(str(message.get("content", "")) for message in provider.requests[0].messages)
            self.assertIn(quote, prompt)
            self.assertNotIn("unquoted", prompt)
            self.assertEqual(budget["requests"], 1)
            self.assertEqual(budget["reserved_tokens"], 0)
            self.assertEqual(unsupported["unavailable_reason"], "provider_output_limit_unsupported")
            self.assertEqual(unsupported_budget["requests"], 0)


if __name__ == "__main__":
    unittest.main()
