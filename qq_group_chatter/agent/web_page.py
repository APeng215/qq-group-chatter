"""One disposable, credential-free Chromium context per browsing turn."""
from __future__ import annotations

import asyncio
import secrets
from contextlib import AsyncExitStack, suppress
from urllib.parse import urlsplit

from playwright.async_api import Error, async_playwright

from qq_group_chatter.services.image_understanding import validate_public_url

_EXTRACT = """() => {
  const visible = e => {
    const r = e.getBoundingClientRect();
    return r.bottom > 0 && r.top < innerHeight && r.width > 0 && r.height > 0;
  };
  return {
    title: document.title.slice(0, 200),
    text: (document.body?.innerText || '').slice(0, 6000),
    urls: [...document.images].filter(e => visible(e) && e.naturalWidth >= 48)
       .map(e => e.currentSrc).filter(u => /^https?:/.test(u)).slice(0, 40)
  };
}"""


class PublicPage:
    def __init__(self, fetch):
        self.fetch = fetch
        self.stack = AsyncExitStack()
        self.page = None
        self.controls = {}
        self.redirect = None
        self.cache = {}
        self.slots = asyncio.Semaphore(6)
        self.remaining = 48 * 1024**2
        self.requests = 100

    async def close(self):
        with suppress(Error):
            await self.stack.aclose()
        self.page = None
        self.controls.clear()
        self.redirect = None
        self.cache.clear()

    async def _route(self, route):
        req = route.request
        try:
            if (req.method != "GET" or req.resource_type not in
                    {"document", "script", "stylesheet", "image", "xhr", "fetch", "font"}
                    or self.requests <= 0 or self.remaining <= 0):
                return await route.abort()
            self.requests -= 1
            async with self.slots:
                if self.redirect and req.url == self.redirect[0] and req.is_navigation_request():
                    final, headers, body = self.redirect
                    self.redirect = None
                else:
                    final, headers, body = await asyncio.to_thread(self.fetch, req.url)
                self.remaining -= len(body)
                if self.remaining < 0:
                    return await route.abort()
                # Never serve another origin's document under the requested identity.
                if req.resource_type == "document" and final != req.url:
                    # Chromium can bypass route interception on automatic redirects.
                    # Explicitly navigate the main frame to the validated final URL.
                    if req.frame == self.page.main_frame:
                        self.redirect = final, headers, body
                        return await route.fulfill(status=200, content_type="text/html", body="<body></body>")
                    return await route.abort()
                if req.resource_type == "image":
                    self.cache[req.url] = body
                safe = {key: value for key, value in headers.items() if key in {
                    "content-type", "content-security-policy", "access-control-allow-origin",
                    "x-content-type-options", "x-frame-options"}}
                await route.fulfill(status=200, headers=safe, body=body)
        except Exception:
            with suppress(Error):
                await route.abort()

    async def _open(self):
        pw = await self.stack.enter_async_context(async_playwright())
        # All permitted downloads are fulfilled by the pinned GET transport.
        # Unhandled requests must hit a closed proxy, including loopback.
        browser = await pw.chromium.launch(
            headless=True, chromium_sandbox=True,
            proxy={"server": "http://127.0.0.1:1", "bypass": "<-loopback>"},
            args=["--force-webrtc-ip-handling-policy=disable_non_proxied_udp",
                  "--disable-background-networking", "--disable-quic"])
        self.stack.push_async_callback(browser.close)
        ctx = await browser.new_context(service_workers="block", accept_downloads=False,
                                        viewport={"width": 1280, "height": 900})
        self.stack.push_async_callback(ctx.close)
        await ctx.route("**/*", self._route)
        await ctx.route_web_socket("**/*", lambda ws: ws.close())
        self.page = await ctx.new_page()
        self.page.set_default_timeout(3500)
        self.page.on("popup", lambda popup: popup.close())

    async def view(self, url, control, scroll):
        if url:
            validate_public_url(url)
        if control and control not in self.controls:
            return {"error": "unknown_control"}, None, {}
        try:
            if self.page is None:
                await self._open()
            page = self.page
            self.requests = 100
            if url or control:
                self.cache.clear()
            self.remaining = 48 * 1024**2 - sum(map(len, self.cache.values()))
            self.redirect = None
            if url:
                await page.goto(url, wait_until="domcontentloaded", timeout=10500)
            elif control:
                await self.controls[control].click(timeout=5500)
            else:
                await page.mouse.wheel(0, 800 * scroll)
            if self.redirect:
                await page.goto(self.redirect[0], wait_until="domcontentloaded", timeout=8000)
            self.controls.clear()
            # Let the rendered page settle without waiting on long-lived polling.
            await page.wait_for_timeout(450)
            validate_public_url(page.url)
            result = await page.evaluate(_EXTRACT)
            result["source"] = urlsplit(page.url).hostname
            result["controls"] = {}
            nodes = await page.query_selector_all('a[href],button:not([type="submit"]):not([disabled])')
            for node in nodes[:200]:
                label = await node.evaluate("""e => {
                    const r = e.getBoundingClientRect();
                    if (e.form || e.download || r.bottom <= 0 || r.top >= innerHeight ||
                        !r.width || !r.height || (e.href && !/^https?:/.test(e.href))) return '';
                    return (e.innerText || e.ariaLabel || e.title || '').trim().slice(0, 80);
                }""")
                if label:
                    key = secrets.token_hex(6)
                    self.controls[key] = node
                    result["controls"][key] = label
                    if len(self.controls) >= 30:
                        break
            shot = await page.screenshot(type="jpeg", quality=88, timeout=3000)
            return result, shot, self.cache
        except Error:
            await self.close()
            return {"error": "page_unavailable"}, None, {}
