"""One disposable, credential-free Chromium context per browsing turn."""
from __future__ import annotations

import asyncio
import secrets
from contextlib import AsyncExitStack, suppress
from urllib.parse import urlsplit

from playwright.async_api import Error, async_playwright

from qq_group_chatter.services.image_understanding import validate_public_url

_EXTRACT = """offset => {
  const visible = e => {
    const r = e.getBoundingClientRect();
    return r.bottom > 0 && r.top < innerHeight && r.width > 0 && r.height > 0;
  };
  const text = document.body?.innerText || '';
  const end = offset + 6000;
  return {
    next_offset: end < text.length ? end : null,
    title: document.title.slice(0, 200),
    text: text.slice(offset, end),
    urls: [...document.images].filter(e => visible(e) && e.naturalWidth >= 48)
       .map(e => e.currentSrc).filter(u => /^https?:/.test(u))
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
        self.exhausted = False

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
                    {"document", "script", "stylesheet", "image", "xhr", "fetch", "font"}):
                return await route.abort()
            if self.requests <= 0 or self.remaining <= 0:
                self.exhausted = True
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
                    self.exhausted = True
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
                    while sum(map(len, self.cache.values())) > 96 * 1024**2:
                        self.cache.pop(next(iter(self.cache)))
                        self.exhausted = True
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

    async def view(self, url, control, scroll, offset=0, control_offset=0):
        if url:
            validate_public_url(url)
        if control and control not in self.controls:
            return {"error": "unknown_control"}, None, {}
        try:
            if self.page is None:
                await self._open()
            page = self.page
            if url or control or scroll is not None:
                # Budget each navigation/scroll. Previously loaded assets must not
                # consume the entire allowance for the next viewport.
                # Increase on a partial load. Bound bursts without accumulating
                # image bytes from all previous scroll positions.
                self.requests = 200 if self.exhausted else 100
                self.remaining = (96 if self.exhausted else 48) * 1024**2
                self.exhausted = False
                if url or control:
                    self.cache.clear()
            self.redirect = None
            if url:
                await page.goto(url, wait_until="domcontentloaded", timeout=10500)
            elif control:
                await self.controls[control].click(timeout=5500)
            elif scroll is not None:
                await page.mouse.wheel(0, 800 * scroll)
            if self.redirect:
                await page.goto(self.redirect[0], wait_until="domcontentloaded", timeout=8000)
            await asyncio.gather(*(node.dispose() for node in self.controls.values()), return_exceptions=True)
            self.controls.clear()
            # Let the rendered page settle without waiting on long-lived polling.
            if url or control or scroll is not None:
                await page.wait_for_timeout(450)
            validate_public_url(page.url)
            result = await page.evaluate(_EXTRACT, offset)
            result["source"] = urlsplit(page.url).hostname
            result["controls"] = {}
            # One browser round trip for visibility, including late DOM nodes.
            visible = await page.evaluate_handle("""start => {
                const nodes = document.querySelectorAll('a[href],button:not([type="submit"]):not([disabled])');
                const batch = [];
                let index = 0;
                for (const e of nodes) {
                    const r = e.getBoundingClientRect();
                    if (e.form || e.download || r.bottom <= 0 || r.top >= innerHeight ||
                        !r.width || !r.height || (e.href && !/^https?:/.test(e.href))) continue;
                    const name = (e.innerText || e.ariaLabel || e.title || '').trim();
                    if (name && index++ >= start) batch.push(e);
                    if (batch.length > 30) break;
                }
                return batch;
            }""", control_offset)
            labels = await visible.evaluate("""nodes => nodes.map(
                e => (e.innerText || e.ariaLabel || e.title || '').trim().slice(0,80))""")
            nodes = await visible.get_properties()
            await visible.dispose()
            for i, label in enumerate(labels[:30]):
                key = secrets.token_hex(6)
                self.controls[key] = nodes[str(i)].as_element()
                result["controls"][key] = label
            if len(labels) > 30:
                await nodes["30"].dispose()
                result["next_control_offset"] = control_offset + 30
            if self.exhausted:
                result["partial"] = "本次网页资源预算已用完，可能缺少内容，可滚动或重新打开。"
            shot = await page.screenshot(type="jpeg", quality=88, timeout=3000) if url or control or scroll is not None else None
            return result, shot, self.cache
        except Error:
            await self.close()
            return {"error": "page_budget_exhausted" if self.exhausted else "page_unavailable"}, None, {}
