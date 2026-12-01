"""Tiny async HTTP client on the standard library (no extra dependency)."""
from __future__ import annotations

import asyncio
import json
import urllib.error
import urllib.parse
import urllib.request
from typing import Any, Protocol

USER_AGENT = "job-hunt-agents/0.1 (personal job search assistant; respectful polling)"
MAX_BYTES = 8 * 1024 * 1024


def _host(url: str) -> str:
    return urllib.parse.urlsplit(url).netloc or url


def _why(exc: BaseException) -> str:
    reason = getattr(exc, "reason", exc)
    text = str(reason)
    if "Name or service not known" in text or "nodename nor servname" in text or "getaddrinfo" in text:
        return "address not found"
    if isinstance(reason, TimeoutError) or "timed out" in text:
        return "timed out"
    return text[:120]


class HttpError(RuntimeError):
    def __init__(self, status: int | None, message: str) -> None:
        super().__init__(message)
        self.status = status


class Http(Protocol):
    async def get_text(self, url: str) -> str: ...
    async def get_json(self, url: str) -> Any: ...


class UrllibHttp:
    def __init__(self, timeout: float = 20.0) -> None:
        self.timeout = timeout

    def _get(self, url: str) -> bytes:
        req = urllib.request.Request(url, headers={"User-Agent": USER_AGENT, "Accept": "application/json, text/html;q=0.9"})
        try:
            with urllib.request.urlopen(req, timeout=self.timeout) as resp:  # noqa: S310 (http/https only)
                return resp.read(MAX_BYTES)
        except urllib.error.HTTPError as exc:
            raise HttpError(exc.code, f"HTTP {exc.code} for {url}") from exc
        except (urllib.error.URLError, TimeoutError) as exc:
            raise HttpError(None, f"could not reach {_host(url)} ({_why(exc)})") from exc

    async def get_text(self, url: str) -> str:
        if not url.startswith(("http://", "https://")):
            raise HttpError(None, "Only http(s) URLs are allowed")
        data = await asyncio.to_thread(self._get, url)
        return data.decode("utf-8", errors="replace")

    async def get_json(self, url: str) -> Any:
        return json.loads(await self.get_text(url))


class FakeHttp:
    """Test double: url → response (str, dict/list, or Exception)."""

    def __init__(self, routes: dict[str, Any]) -> None:
        self.routes = routes
        self.calls: list[str] = []

    async def get_text(self, url: str) -> str:
        self.calls.append(url)
        if url not in self.routes:
            raise HttpError(404, f"HTTP 404 for {url}")
        v = self.routes[url]
        if isinstance(v, Exception):
            raise v
        return v if isinstance(v, str) else json.dumps(v)

    async def get_json(self, url: str) -> Any:
        return json.loads(await self.get_text(url))
