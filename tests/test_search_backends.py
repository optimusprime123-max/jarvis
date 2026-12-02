from __future__ import annotations

import json
import tempfile
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
from unittest.mock import Mock, patch

from jarvis.agent import MissionRunner
from jarvis.config import ProviderSettings, Settings
from jarvis.privacy import MissionPrivacy, PrivacyError
from jarvis.research import ResearchError, SearXNGJSONBackend, normalize_searxng_base_url
from jarvis.storage import StateStore
from jarvis.tools.registry import ToolContext


def _serve_json(body: bytes, *, status: int = 200, content_type: str = "application/json"):
    requests: list[dict[str, object]] = []

    class Handler(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            requests.append({"path": self.path, "headers": dict(self.headers.items())})
            self.send_response(status)
            self.send_header("Content-Type", content_type)
            self.send_header("Content-Length", str(len(body)))
            if status in {301, 302, 303, 307, 308}:
                self.send_header("Location", "http://127.0.0.1:1/private")
            self.end_headers()
            if status not in {301, 302, 303, 307, 308}:
                self.wfile.write(body)

        def log_message(self, _format: str, *_args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
    worker = threading.Thread(target=server.serve_forever, daemon=True)
    worker.start()
    return server, worker, requests


class SearXNGBackendTests(unittest.TestCase):
    def test_configured_loopback_searxng_parses_and_normalizes_results(self) -> None:
        body = json.dumps({"results": [
            {"title": "Official result", "url": "https://example.com/docs", "content": "  Current   release details  "},
            {"title": "Duplicate", "url": "https://example.com/docs", "content": "duplicate"},
            {"title": "Insecure", "url": "http://127.0.0.1/admin", "content": "local endpoint"},
            {"title": "Credential URL", "url": "https://example.net/page?token=secret", "content": "drop"},
            {"title": "Second result", "url": "https://example.org/guide#part", "snippet": "Useful guide."},
        ]}).encode("utf-8")

        server, worker, requests = _serve_json(body)
        try:
            backend = SearXNGJSONBackend(f"http://127.0.0.1:{server.server_port}/metasearch")
            results = backend.search("latest release", 5)
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

        self.assertEqual(backend.name, "searxng-json")
        self.assertEqual([(item.title, item.url, item.snippet) for item in results], [
            ("Official result", "https://example.com/docs", "Current release details"),
            ("Second result", "https://example.org/guide", "Useful guide."),
        ])
        self.assertEqual(len(requests), 1)
        parsed = urlsplit(str(requests[0]["path"]))
        self.assertEqual(parsed.path, "/metasearch/search")
        self.assertEqual(parse_qs(parsed.query), {"q": ["latest release"], "format": ["json"]})
        headers = {key.casefold(): value for key, value in dict(requests[0]["headers"]).items()}
        self.assertEqual(headers["accept"], "application/json")
        self.assertNotIn("cookie", headers)

    def test_configured_searxng_does_not_follow_redirects_or_accept_html(self) -> None:
        for status, content_type, expected in (
            (302, "application/json", "redirected"),
            (200, "text/html", "JSON output may be disabled"),
        ):
            with self.subTest(status=status, content_type=content_type):
                server, worker, requests = _serve_json(b"{}", status=status, content_type=content_type)
                try:
                    backend = SearXNGJSONBackend(f"http://127.0.0.1:{server.server_port}")
                    with self.assertRaisesRegex(ResearchError, expected):
                        backend.search("query", 3)
                finally:
                    server.shutdown()
                    server.server_close()
                    worker.join(timeout=2)
                self.assertEqual(len(requests), 1)

    def test_public_https_search_pins_dns_and_sends_only_bounded_json_request(self) -> None:
        body = json.dumps({"results": [{"title": "Result", "url": "https://example.org/", "content": "Text"}]}).encode()
        response = Mock(status=200, read1=Mock(side_effect=[body, b""]))
        response.getheader.side_effect = lambda name: {
            "Content-Type": "application/json",
            "Content-Encoding": "identity",
            "Content-Length": str(len(body)),
        }.get(name)
        fake_socket = Mock()
        connection = Mock()
        connection.sock = fake_socket
        connection.getresponse.return_value = response

        with patch("jarvis.research._resolve_public_ip", return_value="93.184.216.34") as resolve, patch(
            "jarvis.research._PinnedHTTPSConnection", return_value=connection,
        ) as connection_factory:
            results = SearXNGJSONBackend("https://search.example.com/instance").search("current docs", 2)

        resolve.assert_called_once_with("search.example.com", 443)
        connection_factory.assert_called_once_with("search.example.com", 443, "93.184.216.34", 8)
        method, path = connection.request.call_args.args[:2]
        self.assertEqual(method, "GET")
        parsed = urlsplit(path)
        self.assertEqual(parsed.path, "/instance/search")
        self.assertEqual(parse_qs(parsed.query), {"q": ["current docs"], "format": ["json"]})
        request_headers = connection.request.call_args.kwargs["headers"]
        self.assertNotIn("Cookie", request_headers)
        self.assertEqual(results[0].title, "Result")
        connection.close.assert_called_once()

    def test_mission_uses_configured_searxng_only_under_web_grant(self) -> None:
        body = json.dumps({"results": [{"title": "Primary source", "url": "https://example.org/docs", "content": "Evidence lead."}]}).encode()
        server, worker, requests = _serve_json(body)
        try:
            with tempfile.TemporaryDirectory() as temp:
                root = Path(temp)
                data_dir = root / "data"
                data_dir.mkdir()
                provider = ProviderSettings("fixture", "local", "http://127.0.0.1:11434", "model", "")
                settings = Settings(
                    data_dir=data_dir,
                    config_file=data_dir / "config.json",
                    allowed_roots=(),
                    skills_roots=(),
                    excluded_directories=(),
                    max_index_file_bytes=2_000_000,
                    max_read_bytes=1_000_000,
                    max_tool_rounds=12,
                    providers={"local": provider},
                    default_provider="local",
                    search_adapter="searxng-json",
                    search_base_url=f"http://127.0.0.1:{server.server_port}",
                )
                with StateStore(settings.database_path) as store:
                    mission_id = store.create_mission("Find current product docs", "local", {"locality": "local"}, [])
                    runner = MissionRunner(
                        settings, store, "local", provider, lambda *_: False, provider=Mock(),
                    )
                    context = ToolContext(
                        settings, store, MissionPrivacy("local", web_access_approved=True), mission_id,
                    )
                    result = runner.registry.execute(
                        "research.search", {"query": "product docs"}, context,
                        lambda *_: self.fail("Search is read-only and needs no action approval."),
                    )
                    denied_context = ToolContext(settings, store, MissionPrivacy("local"), mission_id)
                    with self.assertRaises(PrivacyError):
                        runner.registry.execute(
                            "research.search", {"query": "must not leave"}, denied_context,
                            lambda *_: self.fail("Denied web search must not prompt for action approval."),
                        )
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)

        self.assertEqual(result["provider"], "searxng-json")
        self.assertEqual(result["results"][0]["title"], "Primary source")
        self.assertEqual(len(requests), 1)
        self.assertEqual(parse_qs(urlsplit(str(requests[0]["path"])).query)["q"], ["product docs"])

    def test_searxng_url_policy_allows_public_https_and_only_explicit_loopback_http(self) -> None:
        self.assertEqual(
            normalize_searxng_base_url("https://search.example.com/metasearch/"),
            "https://search.example.com/metasearch",
        )
        self.assertEqual(
            normalize_searxng_base_url("http://127.0.0.1:8888/metasearch"),
            "http://127.0.0.1:8888/metasearch",
        )
        for url in (
            "http://search.example.com:8888",
            "http://127.0.0.1",
            "https://search.example.com:8443",
            "https://user:pass@search.example.com",
            "https://search.example.com/?token=secret",
            "https://127.0.0.1",
            "file:///tmp/searxng",
        ):
            with self.subTest(url=url), self.assertRaises(ResearchError):
                normalize_searxng_base_url(url)


if __name__ == "__main__":
    unittest.main()
