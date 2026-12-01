"""Background browser for careers pages that only show jobs after JavaScript runs.

Uses Playwright with headless Chromium. Started on first use and closed after each scan,
so it takes no memory while the bot is idle. Images, fonts and media are not downloaded.
"""
from __future__ import annotations

import asyncio
import logging
from typing import Any, Protocol

from .http import USER_AGENT, HttpError

log = logging.getLogger(__name__)

_SKIP = {"image", "media", "font"}


class Browser(Protocol):
    async def render(self, url: str) -> str: ...
    async def aclose(self) -> None: ...


def browser_available() -> bool:
    try:
        import playwright.async_api  # noqa: F401
    except ImportError:
        return False
    return True


class PlaywrightBrowser:
    def __init__(self, timeout_s: float = 25.0) -> None:
        self.timeout_ms = int(timeout_s * 1000)
        self._pw: Any = None
        self._browser: Any = None
        self._lock = asyncio.Lock()

    async def _ensure(self) -> Any:
        async with self._lock:
            if self._browser is None:
                from playwright.async_api import async_playwright

                self._pw = await async_playwright().start()
                self._browser = await self._pw.chromium.launch(
                    headless=True, args=["--disable-dev-shm-usage", "--no-sandbox"])
            return self._browser

    async def render(self, url: str) -> str:
        if not url.startswith(("http://", "https://")):
            raise HttpError(None, "Only http(s) URLs are allowed")
        try:
            browser = await self._ensure()
        except Exception as exc:  # noqa: BLE001 (missing browser binary, sandbox issues, ...)
            raise HttpError(None, f"background browser couldn't start ({str(exc).splitlines()[0][:120]})") from exc
        context = await browser.new_context(user_agent=USER_AGENT, java_script_enabled=True, locale="en-US")
        try:
            page = await context.new_page()
            await page.route("**/*", lambda route: route.abort() if route.request.resource_type in _SKIP
                             else route.continue_())
            try:
                resp = await page.goto(url, wait_until="domcontentloaded", timeout=self.timeout_ms)
            except Exception as exc:  # noqa: BLE001
                raise HttpError(None, f"browser couldn't open {url} ({str(exc).splitlines()[0][:120]})") from exc
            if resp is not None and resp.status >= 400:
                raise HttpError(resp.status, f"HTTP {resp.status} for {url}")
            try:
                await page.wait_for_load_state("networkidle", timeout=8000)
            except Exception:  # noqa: BLE001 (busy pages never go idle; what we have is fine)
                pass
            for _ in range(3):  # trigger lazy-loaded job lists
                await page.mouse.wheel(0, 4000)
                await page.wait_for_timeout(400)
            return await page.content()
        finally:
            await context.close()

    async def aclose(self) -> None:
        async with self._lock:
            if self._browser is not None:
                try:
                    await self._browser.close()
                    await self._pw.stop()
                except Exception as exc:  # noqa: BLE001
                    log.warning("closing browser: %s", exc)
            self._browser = self._pw = None


class FakeBrowser:
    """Test double: url → rendered HTML."""

    def __init__(self, pages: dict[str, str]) -> None:
        self.pages = pages
        self.calls: list[str] = []
        self.closed = 0

    async def render(self, url: str) -> str:
        self.calls.append(url)
        if url not in self.pages:
            raise HttpError(404, f"HTTP 404 for {url}")
        return self.pages[url]

    async def aclose(self) -> None:
        self.closed += 1
