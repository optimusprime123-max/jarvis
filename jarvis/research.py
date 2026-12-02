from __future__ import annotations

import codecs
import hashlib
import http.client
import ipaddress
import json
import re
import socket
import ssl
from dataclasses import dataclass
from datetime import datetime, timezone
from html.parser import HTMLParser
from typing import Protocol
from urllib.parse import parse_qs, parse_qsl, quote, unquote, urlencode, urljoin, urlsplit, urlunsplit


SEARCH_ENDPOINT = "https://html.duckduckgo.com/html/"
MAX_QUERY_CHARS = 240
MAX_SEARCH_RESPONSE_BYTES = 800_000
MAX_PAGE_RESPONSE_BYTES = 1_000_000
MAX_PAGE_TEXT_CHARS = 32_000
MAX_REDIRECTS = 3
REQUEST_TIMEOUT_SECONDS = 8
TOTAL_REQUEST_SECONDS = 24
USER_AGENT = "Jarvis/0.1"

_SENSITIVE_QUERY_NAMES = {
    "access_token", "api_key", "apikey", "auth", "authorization", "code", "key",
    "password", "passwd", "secret", "session", "signature", "sig", "token",
    "x-amz-credential", "x-amz-signature", "awsaccesskeyid", "oauth_token",
}
_REDIRECT_STATUSES = {301, 302, 303, 307, 308}
_ALLOWED_MEDIA_TYPES = {"text/html", "application/xhtml+xml", "text/plain"}


class ResearchError(RuntimeError):
    """A bounded public-web research operation could not safely complete."""


@dataclass(frozen=True)
class SearchResult:
    title: str
    url: str
    snippet: str


@dataclass(frozen=True)
class FetchedPage:
    url: str
    title: str
    content_type: str
    text: str
    content_sha256: str
    retrieved_at: str
    response_bytes: int
    truncated: bool


class SearchBackend(Protocol):
    """A replaceable search adapter; implementations must return public HTTPS results."""

    name: str

    def search(self, query: str, limit: int) -> list[SearchResult]: ...


class _PinnedHTTPSConnection(http.client.HTTPSConnection):
    """Connect to an already-validated public IP while retaining TLS hostname checks."""

    def __init__(self, host: str, port: int, address: str, timeout: float):
        super().__init__(host, port, timeout=timeout, context=ssl.create_default_context())
        self._pinned_address = address

    def connect(self) -> None:
        raw_socket = socket.create_connection(
            (self._pinned_address, self.port), self.timeout, self.source_address
        )
        try:
            self.sock = self._context.wrap_socket(raw_socket, server_hostname=self.host)
        except Exception:
            raw_socket.close()
            raise


class _DuckDuckGoParser(HTMLParser):
    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.results: list[SearchResult] = []
        self._current_url = ""
        self._title: list[str] = []
        self._snippet: list[str] = []
        self._capture: str | None = None

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag != "a":
            return
        values = dict(attrs)
        classes = set((values.get("class") or "").split())
        if "result__a" in classes:
            self._finish_result()
            self._current_url = _unwrap_search_url(values.get("href") or "")
            self._capture = "title"
        elif "result__snippet" in classes and self._current_url:
            self._capture = "snippet"

    def handle_endtag(self, tag: str) -> None:
        if tag == "a":
            self._capture = None

    def handle_data(self, data: str) -> None:
        if self._capture == "title":
            self._title.append(data)
        elif self._capture == "snippet":
            self._snippet.append(data)

    def close(self) -> None:
        super().close()
        self._finish_result()

    def _finish_result(self) -> None:
        title = _clean_text(" ".join(self._title), 300)
        snippet = _clean_text(" ".join(self._snippet), 700)
        if title and self._current_url:
            self.results.append(SearchResult(title, self._current_url, snippet))
        self._current_url = ""
        self._title = []
        self._snippet = []
        self._capture = None


class _PageTextParser(HTMLParser):
    _SKIP = {"script", "style", "noscript", "svg", "iframe", "nav", "footer", "form"}
    _BLOCK = {
        "address", "article", "blockquote", "br", "dd", "div", "dl", "dt", "figcaption",
        "h1", "h2", "h3", "h4", "h5", "h6", "hr", "li", "main", "ol", "p", "pre",
        "section", "table", "td", "th", "tr", "ul",
    }
    _VOID = {"area", "base", "br", "col", "embed", "hr", "img", "input", "link", "meta", "param", "source", "track", "wbr"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.title_parts: list[str] = []
        self.text_parts: list[str] = []
        self._skip_stack: list[str] = []
        self._in_title = False
        self._char_count = 0
        self.truncated = False

    def handle_starttag(self, tag: str, _attrs: list[tuple[str, str | None]]) -> None:
        if self._skip_stack:
            if tag not in self._VOID:
                self._skip_stack.append(tag)
            return
        if tag in self._SKIP:
            if tag not in self._VOID:
                self._skip_stack.append(tag)
            return
        if tag == "title":
            self._in_title = True
        if tag in self._BLOCK:
            self.text_parts.append(" ")

    def handle_endtag(self, tag: str) -> None:
        if self._skip_stack:
            if tag in self._skip_stack:
                index = len(self._skip_stack) - 1 - self._skip_stack[::-1].index(tag)
                del self._skip_stack[index:]
            return
        if tag == "title":
            self._in_title = False
        if tag in self._BLOCK:
            self.text_parts.append(" ")

    def handle_data(self, data: str) -> None:
        if self._skip_stack:
            return
        if self._in_title:
            self.title_parts.append(data)
            return
        if self._char_count >= MAX_PAGE_TEXT_CHARS:
            self.truncated = True
            return
        remaining = MAX_PAGE_TEXT_CHARS - self._char_count
        piece = data[:remaining]
        self.text_parts.append(piece)
        self._char_count += len(piece)
        if len(piece) < len(data):
            self.truncated = True


class DuckDuckGoHTMLBackend:
    """Keyless, best-effort adapter for DuckDuckGo's no-JavaScript HTML results page."""

    name = "duckduckgo-html"

    def search(self, query: str, limit: int) -> list[SearchResult]:
        clean_query = _validate_search_request(query, limit)
        search_url = SEARCH_ENDPOINT + "?" + urlencode({"q": clean_query})
        body, media_type, _final_url, _content_type = _get_public_https(
            search_url, max_bytes=MAX_SEARCH_RESPONSE_BYTES, allowed_types={"text/html"}
        )
        if media_type != "text/html":
            raise ResearchError("The search provider returned an unsupported response type.")
        page = body.decode("utf-8", errors="replace")
        lowered = page.casefold()
        if any(marker in lowered for marker in (
            "anomaly-modal",
            "anomaly-modal__title",
            "unusual traffic from your computer network",
            "automated requests from your computer network",
        )):
            raise ResearchError("The search provider requires an interactive check; no results were collected.")
        parser = _DuckDuckGoParser()
        parser.feed(page)
        parser.close()
        results: list[SearchResult] = []
        seen: set[str] = set()
        for result in parser.results:
            if result.url in seen:
                continue
            seen.add(result.url)
            results.append(result)
            if len(results) >= limit:
                break
        return results


class SearXNGJSONBackend:
    """JSON adapter for an explicitly configured SearXNG instance."""

    name = "searxng-json"

    def __init__(self, base_url: str):
        self.base_url = normalize_searxng_base_url(base_url)

    def search(self, query: str, limit: int) -> list[SearchResult]:
        clean_query = _validate_search_request(query, limit)
        body = _get_searxng_json(self.base_url, clean_query)
        try:
            payload = json.loads(body.decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise ResearchError("The configured SearXNG instance returned invalid JSON.") from exc
        if not isinstance(payload, dict) or not isinstance(payload.get("results"), list):
            raise ResearchError("The configured SearXNG response has no results list.")

        results: list[SearchResult] = []
        seen: set[str] = set()
        for item in payload["results"][:100]:
            if not isinstance(item, dict):
                continue
            raw_url = item.get("url")
            raw_title = item.get("title")
            raw_snippet = item.get("content", item.get("snippet", ""))
            if not isinstance(raw_url, str) or not isinstance(raw_title, str):
                continue
            try:
                url = normalize_public_https_url(raw_url)
            except ResearchError:
                continue
            title = _clean_text(raw_title, 300)
            snippet = _clean_text(raw_snippet, 700) if isinstance(raw_snippet, str) else ""
            if not title or url in seen:
                continue
            seen.add(url)
            results.append(SearchResult(title=title, url=url, snippet=snippet))
            if len(results) >= limit:
                break
        return results


def create_search_backend(adapter: str, base_url: str = "") -> SearchBackend:
    normalized_adapter = adapter.strip().casefold()
    if normalized_adapter == "duckduckgo-html":
        if base_url.strip():
            raise ResearchError("DuckDuckGo search does not accept a configured base URL.")
        return DuckDuckGoHTMLBackend()
    if normalized_adapter == "searxng-json":
        return SearXNGJSONBackend(base_url)
    raise ResearchError("The configured search adapter is not supported.")


def normalize_searxng_base_url(base_url: str) -> str:
    if not isinstance(base_url, str) or not base_url.strip() or len(base_url) > 4096:
        raise ResearchError("The SearXNG base URL must contain 1 to 4096 characters.")
    if any(ord(character) < 32 for character in base_url):
        raise ResearchError("The SearXNG base URL contains unsupported control characters.")
    try:
        parts = urlsplit(base_url.strip())
        port = parts.port
    except ValueError as exc:
        raise ResearchError("The SearXNG base URL is malformed.") from exc
    if parts.username is not None or parts.password is not None or parts.query or parts.fragment:
        raise ResearchError("The SearXNG base URL cannot contain credentials, a query, or a fragment.")
    host = (parts.hostname or "").casefold().rstrip(".")
    if not host:
        raise ResearchError("The SearXNG base URL has no hostname.")
    if parts.scheme.casefold() == "https":
        if port not in (None, 443):
            raise ResearchError("A remote SearXNG endpoint must use standard HTTPS port 443.")
        normalized = normalize_public_https_url(base_url.strip())
    elif parts.scheme.casefold() == "http":
        if host not in {"127.0.0.1", "::1"}:
            raise ResearchError("Plain HTTP is allowed only for an explicitly configured loopback SearXNG instance.")
        if port is None or not 1 <= port <= 65535:
            raise ResearchError("A loopback SearXNG URL must specify a valid port.")
        if parts.path and any(segment in {".", ".."} for segment in unquote(parts.path).split("/")):
            raise ResearchError("The SearXNG base URL contains an unsupported path.")
        host_part = f"[{host}]" if ":" in host else host
        path = quote(parts.path.rstrip("/") or "", safe="/%:@!$&'()*+,;=-._~")
        normalized = urlunsplit(("http", f"{host_part}:{port}", path, "", ""))
    else:
        raise ResearchError("SearXNG must use public HTTPS or loopback HTTP.")
    normalized_parts = urlsplit(normalized)
    if normalized_parts.path and any(segment in {".", ".."} for segment in unquote(normalized_parts.path).split("/")):
        raise ResearchError("The SearXNG base URL contains an unsupported path.")
    return normalized.rstrip("/")


def _get_searxng_json(base_url: str, query: str) -> bytes:
    parts = urlsplit(base_url)
    host = parts.hostname or ""
    is_https = parts.scheme == "https"
    port = 443 if is_https else parts.port
    timeout = REQUEST_TIMEOUT_SECONDS
    if is_https:
        address = _resolve_public_ip(host, 443)
        connection: http.client.HTTPConnection = _PinnedHTTPSConnection(host, 443, address, timeout)
    else:
        # The URL validator accepts only numeric loopback hosts for plain HTTP.
        connection = http.client.HTTPConnection(host, port, timeout=timeout)

    endpoint_path = (parts.path.rstrip("/") + "/search") or "/search"
    request_path = endpoint_path + "?" + urlencode({"q": query, "format": "json"})
    deadline = _monotonic() + REQUEST_TIMEOUT_SECONDS
    response: http.client.HTTPResponse | None = None
    try:
        connection.request(
            "GET",
            request_path,
            headers={
                "Accept": "application/json",
                "Accept-Encoding": "identity",
                "Connection": "close",
                "User-Agent": USER_AGENT,
            },
        )
        response = connection.getresponse()
        if response.status in _REDIRECT_STATUSES:
            response.close()
            raise ResearchError("The configured SearXNG endpoint redirected; redirects are not followed.")
        if response.status < 200 or response.status >= 300:
            response.close()
            raise ResearchError(f"The configured SearXNG endpoint returned HTTP {response.status}.")
        content_type = (response.getheader("Content-Type") or "").split(";", 1)[0].strip().casefold()
        if content_type != "application/json" and not (
            content_type.startswith("application/") and content_type.endswith("+json")
        ):
            response.close()
            raise ResearchError("The configured SearXNG instance did not return JSON; JSON output may be disabled.")
        encoding = (response.getheader("Content-Encoding") or "identity").casefold()
        if encoding not in {"", "identity"}:
            response.close()
            raise ResearchError("Compressed SearXNG responses are not accepted by this bounded adapter.")
        content_length = response.getheader("Content-Length")
        if content_length:
            try:
                if int(content_length) > MAX_SEARCH_RESPONSE_BYTES:
                    response.close()
                    raise ResearchError("The SearXNG response exceeds the configured size limit.")
            except ValueError:
                pass
        body = _read_bounded_response(response, connection, MAX_SEARCH_RESPONSE_BYTES, deadline)
        return body
    except ResearchError:
        raise
    except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError) as exc:
        raise ResearchError("The configured SearXNG request failed due to a network or TLS error.") from exc
    finally:
        try:
            if response is not None:
                response.close()
        finally:
            connection.close()


def _validate_search_request(query: str, limit: int) -> str:
    if not isinstance(query, str):
        raise ResearchError("Search queries must be text.")
    clean_query = query.strip()
    if not clean_query or len(clean_query) > MAX_QUERY_CHARS:
        raise ResearchError(f"Search queries must contain 1 to {MAX_QUERY_CHARS} characters.")
    if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 8:
        raise ResearchError("Search result limit must be an integer from 1 to 8.")
    if any(ord(character) < 32 for character in clean_query):
        raise ResearchError("Search query contains unsupported control characters.")
    return clean_query


def fetch_public_page(url: str) -> FetchedPage:
    normalized_url = normalize_public_https_url(url)
    deadline = _monotonic() + TOTAL_REQUEST_SECONDS
    response, media_type, final_url, content_type_header = _get_public_https(
        normalized_url,
        max_bytes=MAX_PAGE_RESPONSE_BYTES,
        allowed_types=_ALLOWED_MEDIA_TYPES,
        deadline=deadline,
    )
    charset = _content_charset(content_type_header)
    try:
        codecs.lookup(charset)
    except LookupError as exc:
        raise ResearchError("The page declared an unsupported text encoding.") from exc
    decoded = response.decode(charset, errors="replace")
    truncated = len(response) >= MAX_PAGE_RESPONSE_BYTES
    if media_type == "text/plain":
        title = urlsplit(final_url).hostname or "Public text page"
        text = _clean_text(decoded, MAX_PAGE_TEXT_CHARS)
        truncated = truncated or len(decoded) > MAX_PAGE_TEXT_CHARS
    else:
        parser = _PageTextParser()
        parser.feed(decoded)
        parser.close()
        title = _clean_text(" ".join(parser.title_parts), 300) or (urlsplit(final_url).hostname or "Public page")
        text = _clean_text(" ".join(parser.text_parts), MAX_PAGE_TEXT_CHARS)
        truncated = truncated or parser.truncated
    if not text:
        raise ResearchError("The public page did not contain readable text.")
    return FetchedPage(
        url=final_url,
        title=title,
        content_type=media_type,
        text=text,
        content_sha256=hashlib.sha256(text.encode("utf-8")).hexdigest(),
        retrieved_at=datetime.now(timezone.utc).isoformat(),
        response_bytes=len(response),
        truncated=truncated,
    )


def _get_public_https(
    url: str,
    *,
    max_bytes: int,
    allowed_types: set[str],
    deadline: float | None = None,
) -> tuple[bytes, str, str, str]:
    current_url = normalize_public_https_url(url)
    deadline = deadline or (_monotonic() + TOTAL_REQUEST_SECONDS)
    for redirect_count in range(MAX_REDIRECTS + 1):
        if _monotonic() >= deadline:
            raise ResearchError("The public-web request exceeded its time limit.")
        parts = urlsplit(current_url)
        host = parts.hostname or ""
        port = 443
        address = _resolve_public_ip(host, port)
        timeout = max(0.1, min(REQUEST_TIMEOUT_SECONDS, deadline - _monotonic()))
        connection = _PinnedHTTPSConnection(host, port, address, timeout)
        path = parts.path or "/"
        if parts.query:
            path += "?" + parts.query
        try:
            connection.request(
                "GET",
                path,
                headers={
                    "Accept": ", ".join(sorted(allowed_types)),
                    "Accept-Encoding": "identity",
                    "Connection": "close",
                    "User-Agent": USER_AGENT,
                },
            )
            response = connection.getresponse()
            if response.status in _REDIRECT_STATUSES:
                location = response.getheader("Location")
                response.close()
                if not location or redirect_count >= MAX_REDIRECTS:
                    raise ResearchError("The public page exceeded the safe redirect limit.")
                current_url = normalize_public_https_url(urljoin(current_url, location))
                continue
            if response.status < 200 or response.status >= 300:
                response.close()
                raise ResearchError(f"The public host returned HTTP {response.status}.")
            encoding = (response.getheader("Content-Encoding") or "identity").casefold()
            if encoding not in {"", "identity"}:
                response.close()
                raise ResearchError("Compressed web responses are not accepted by this bounded fetcher.")
            content_type_header = response.getheader("Content-Type") or ""
            media_type = content_type_header.split(";", 1)[0].strip().casefold()
            if media_type not in allowed_types:
                response.close()
                raise ResearchError("The public page used an unsupported content type.")
            length = response.getheader("Content-Length")
            if length:
                try:
                    if int(length) > max_bytes:
                        response.close()
                        raise ResearchError("The public page exceeds the configured response-size limit.")
                except ValueError:
                    pass
            body = _read_bounded_response(response, connection, max_bytes, deadline)
            response.close()
            if len(body) > max_bytes:
                raise ResearchError("The public page exceeds the configured response-size limit.")
            return body, media_type, current_url, content_type_header
        except ResearchError:
            raise
        except (OSError, ssl.SSLError, http.client.HTTPException, TimeoutError) as exc:
            raise ResearchError("The public-web request failed due to a network or TLS error.") from exc
        finally:
            connection.close()
    raise ResearchError("The public page exceeded the safe redirect limit.")


def _read_bounded_response(
    response: http.client.HTTPResponse,
    connection: http.client.HTTPConnection,
    max_bytes: int,
    deadline: float,
) -> bytes:
    chunks: list[bytes] = []
    total = 0
    while total <= max_bytes:
        remaining = deadline - _monotonic()
        if remaining <= 0:
            raise ResearchError("The public-web request exceeded its time limit.")
        if connection.sock is not None:
            connection.sock.settimeout(remaining)
        try:
            chunk = response.read1(min(64 * 1024, max_bytes + 1 - total))
        except TimeoutError as exc:
            raise ResearchError("The public-web response exceeded its time limit.") from exc
        if not chunk:
            break
        chunks.append(chunk)
        total += len(chunk)
        if total > max_bytes:
            raise ResearchError("The public page exceeds the configured response-size limit.")
    return b"".join(chunks)


def normalize_public_https_url(url: str) -> str:
    if not isinstance(url, str) or not url or len(url) > 4096:
        raise ResearchError("A page URL must contain 1 to 4096 characters.")
    if any(ord(character) < 32 for character in url):
        raise ResearchError("The page URL contains unsupported control characters.")
    try:
        parts = urlsplit(url.strip())
        port = parts.port
    except ValueError as exc:
        raise ResearchError("The page URL is malformed.") from exc
    if parts.scheme.casefold() != "https":
        raise ResearchError("Only public HTTPS pages can be fetched.")
    if parts.username is not None or parts.password is not None:
        raise ResearchError("URLs containing embedded credentials are blocked.")
    if port not in (None, 443):
        raise ResearchError("Only the standard HTTPS port is allowed.")
    raw_host = parts.hostname
    if not raw_host:
        raise ResearchError("The page URL has no hostname.")
    try:
        host = raw_host.encode("idna").decode("ascii").casefold().rstrip(".")
    except UnicodeError as exc:
        raise ResearchError("The page hostname is invalid.") from exc
    if not host or host == "localhost" or host.endswith((".localhost", ".local", ".internal", ".test", ".example", ".invalid")):
        raise ResearchError("Local and reserved hostnames cannot be fetched.")
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None and not literal.is_global:
        raise ResearchError("Private, loopback, and reserved IP addresses cannot be fetched.")
    try:
        query_pairs = parse_qsl(parts.query, keep_blank_values=True, max_num_fields=128)
    except ValueError as exc:
        raise ResearchError("The page URL has too many query fields.") from exc
    normalized_query_names = {
        re.sub(r"[^a-z0-9]+", "", key.casefold()) for key, _value in query_pairs
    }
    blocked_query_names = {
        re.sub(r"[^a-z0-9]+", "", key) for key in _SENSITIVE_QUERY_NAMES
    }
    if normalized_query_names & blocked_query_names:
        raise ResearchError("URLs with token, credential, or secret query parameters are blocked.")
    netloc_host = f"[{host}]" if ":" in host else host
    path = quote(parts.path or "/", safe="/%:@!$&'()*+,;=-._~")
    return urlunsplit(("https", netloc_host, path, urlencode(query_pairs, doseq=True), ""))


def _resolve_public_ip(host: str, port: int) -> str:
    try:
        literal = ipaddress.ip_address(host)
    except ValueError:
        literal = None
    if literal is not None:
        if not literal.is_global:
            raise ResearchError("Private, loopback, and reserved IP addresses cannot be fetched.")
        return str(literal)
    try:
        resolved = socket.getaddrinfo(host, port, type=socket.SOCK_STREAM)
    except OSError as exc:
        raise ResearchError("The public page hostname could not be resolved.") from exc
    addresses: list[str] = []
    for item in resolved:
        raw_address = str(item[4][0]).split("%", 1)[0]
        try:
            address = ipaddress.ip_address(raw_address)
        except ValueError as exc:
            raise ResearchError("The public page hostname returned an invalid IP address.") from exc
        if not address.is_global:
            raise ResearchError("The hostname resolves to a private or reserved network address.")
        candidate = str(address)
        if candidate not in addresses:
            addresses.append(candidate)
    if not addresses:
        raise ResearchError("The public page hostname has no usable IP address.")
    return addresses[0]


def _unwrap_search_url(raw_url: str) -> str:
    if not raw_url:
        return ""
    candidate = urljoin(SEARCH_ENDPOINT, raw_url)
    try:
        parts = urlsplit(candidate)
        if (parts.hostname or "").casefold() in {"duckduckgo.com", "www.duckduckgo.com"} and parts.path.startswith("/l/"):
            target = parse_qs(parts.query).get("uddg", [""])[0]
            if target:
                candidate = target
        return normalize_public_https_url(candidate)
    except ResearchError:
        return ""


def _content_charset(content_type: str) -> str:
    match = re.search(r"(?i)(?:^|;)\s*charset\s*=\s*[\"']?([^;\"'\s]+)", content_type)
    return match.group(1) if match else "utf-8"


def _clean_text(value: str, max_chars: int) -> str:
    clean = " ".join(value.split())
    return clean[:max_chars]


def _monotonic() -> float:
    from time import monotonic

    return monotonic()
