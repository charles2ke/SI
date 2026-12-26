"""Browser service: headless Chromium pages that agents and people drive over HTTP.

Run with ``uvicorn si.browser.server:app --port 8100`` after ``uv sync --extra browser`` and
``playwright install chromium``. Sessions live in memory and expire when idle. Only the SI API
and worker should reach this service: every request needs ``SI_BROWSER_TOKEN`` and names the
project that owns the session.

Pages may load only hosts in ``SI_BROWSER_ALLOWED_HOSTS`` (``example.com``, ``*.example.com``
or ``*`` for any public host) that resolve to public addresses. Chromium resolves names again
when it connects and WebSocket traffic is not intercepted, so also run this service on a network
that cannot reach internal services (docker-compose does).
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import hmac
import html
import ipaddress
import json
import logging
import os
import re
import socket
import time
import uuid
import weakref
from collections.abc import AsyncIterator, Awaitable, Callable
from dataclasses import dataclass, field
from typing import Annotated, Any
from urllib.parse import urljoin, urlsplit

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Response
from pydantic import BaseModel, ConfigDict, Field, field_validator

from si.browser import MAX_ACTIONS, SESSION_ID, VIEWPORT, parse_actions
from si.config import DEMO_BROWSER_TOKEN, MIN_SECRET_LENGTH

log = logging.getLogger("si.browser")
JPEG_QUALITY = 70
NAVIGATION_TIMEOUT_MS = 15_000
# With the load wait and screenshot below, a response stays inside the client's 25 seconds.
BATCH_TIMEOUT = 15.0
# Wait for another batch in the same session at most this long, then report it busy. The lock
# wait, batch, load wait (2 s) and screenshot (5 s) stay inside the client's 25 second timeout,
# so a batch never runs after its caller has given up and reported a failure.
LOCK_WAIT = 2.0
MAX_REDIRECTS = 5
DNS_TTL = 60.0
SCROLL_SETTLE = 0.3
KEYS = {
    "CTRL": "Control", "CONTROL": "Control", "CMD": "Meta", "COMMAND": "Meta", "META": "Meta",
    "SUPER": "Meta", "WIN": "Meta", "ALT": "Alt", "OPTION": "Alt", "SHIFT": "Shift",
    "ENTER": "Enter", "RETURN": "Enter", "ESC": "Escape", "ESCAPE": "Escape", "TAB": "Tab",
    "SPACE": "Space", "BACKSPACE": "Backspace", "DELETE": "Delete", "DEL": "Delete",
    "HOME": "Home", "END": "End", "PAGEUP": "PageUp", "PGUP": "PageUp",
    "PAGEDOWN": "PageDown", "PGDN": "PageDown", "UP": "ArrowUp", "DOWN": "ArrowDown",
    "LEFT": "ArrowLeft", "RIGHT": "ArrowRight", "ARROWUP": "ArrowUp", "ARROWDOWN": "ArrowDown",
    "ARROWLEFT": "ArrowLeft", "ARROWRIGHT": "ArrowRight", "INSERT": "Insert",
    **{f"F{number}": f"F{number}" for number in range(1, 13)},
}


def _int_env(name: str, default: int) -> int:
    return int(os.getenv(name) or default)


def allowed_patterns() -> tuple[str, ...]:
    return tuple(
        host.strip().lower().rstrip(".")
        for host in os.getenv("SI_BROWSER_ALLOWED_HOSTS", "").split(",") if host.strip()
    )


def host_allowed(hostname: str, patterns: tuple[str, ...]) -> bool:
    hostname = hostname.lower().rstrip(".")
    for pattern in patterns:
        if pattern == "*" or pattern == hostname:
            return True
        if pattern.startswith("*.") and hostname.endswith(pattern[1:]):
            return True
    return False


def key_combo(keys: list[str]) -> str:
    """Map Muse/xdotool style key names to a Playwright combination such as Control+a."""
    names = [KEYS.get(key.upper(), key) for key in keys]
    if len(names) > 1:
        # With modifiers, a capital letter would also need Shift; Shift must be explicit.
        names = [name.lower() if len(name) == 1 else name for name in names]
    return "+".join(names)


class UnsafeDestination(ValueError):
    pass


@dataclass
class NavigationRedirectState:
    token: object
    redirects: int = 0
    awaiting_navigation: bool = False


class NetworkGuard:
    """Allows page requests only to allowlisted hosts that resolve to public addresses."""

    def __init__(self, patterns: tuple[str, ...] | None = None,
                 resolve: Callable[[str, int], Awaitable[set[str]]] | None = None):
        self.patterns = allowed_patterns() if patterns is None else patterns
        self.resolve = resolve or self._resolve
        self.cache: dict[tuple[str, int], tuple[float, bool]] = {}
        self.navigation_redirects: weakref.WeakKeyDictionary[Any, NavigationRedirectState] = (
            weakref.WeakKeyDictionary())

    @staticmethod
    async def _resolve(hostname: str, port: int) -> set[str]:
        entries = await asyncio.get_running_loop().getaddrinfo(
            hostname, port, type=socket.SOCK_STREAM)
        return {str(entry[4][0]) for entry in entries}

    async def check(self, url: str) -> None:
        """Raise UnsafeDestination unless the page may load this URL."""
        parsed = urlsplit(url)
        if parsed.scheme in {"data", "blob", "about"}:
            return
        if parsed.scheme not in {"http", "https"} or not parsed.hostname:
            raise UnsafeDestination("Only HTTP(S) pages are allowed")
        if parsed.username is not None or parsed.password is not None:
            raise UnsafeDestination("URLs with credentials are not allowed")
        hostname = parsed.hostname.lower().rstrip(".")
        if not host_allowed(hostname, self.patterns):
            raise UnsafeDestination(f"{hostname} is not in SI_BROWSER_ALLOWED_HOSTS")
        try:
            port = parsed.port or (443 if parsed.scheme == "https" else 80)
        except ValueError as exc:
            raise UnsafeDestination("Invalid port") from exc
        cached = self.cache.get((hostname, port))
        if cached and cached[0] > time.monotonic():
            public = cached[1]
        else:
            try:
                addresses = await self.resolve(hostname, port)
            except (OSError, ValueError) as exc:
                raise UnsafeDestination(f"{hostname} cannot be resolved") from exc
            public = bool(addresses) and all(
                ipaddress.ip_address(address).is_global
                and not ipaddress.ip_address(address).is_multicast
                for address in addresses
            )
            if len(self.cache) > 1000:
                self.cache.clear()
            self.cache[(hostname, port)] = (time.monotonic() + DNS_TTL, public)
        if not public:
            raise UnsafeDestination("Non-public network destinations are forbidden")

    async def route(self, route: Any) -> None:
        request = route.request
        is_navigation = False
        frame = None
        navigation_token = None
        response = None
        try:
            is_navigation = request.is_navigation_request()
            if is_navigation:
                # Popup requests may not have a frame until their first response commits.
                with contextlib.suppress(Exception):
                    frame = request.frame
            if frame is not None:
                try:
                    state = self.navigation_redirects.get(frame)
                    if state is not None and state.awaiting_navigation:
                        navigation_token = state.token
                        redirect_count = state.redirects
                    else:
                        navigation_token = object()
                        redirect_count = 0
                    # A fulfilled redirect page starts the next navigation on this frame.
                    # Reserve it before awaiting so concurrent requests cannot share a budget.
                    self.navigation_redirects[frame] = NavigationRedirectState(
                        navigation_token, redirects=redirect_count, awaiting_navigation=False)
                except TypeError:
                    # If a wrapper cannot be weakly referenced, follow this one navigation's
                    # checked redirect chain locally instead of retaining a frame identifier.
                    frame = None
            await self.check(request.url)
            if urlsplit(request.url).scheme not in {"http", "https"}:
                self._clear_navigation(frame, navigation_token)
                await route.continue_()
                return
            # Chromium follows redirects without calling route handlers again, so SI makes the
            # request and checks every hop itself.
            response = await route.fetch(max_redirects=0)
            url = request.url
            for hops in range(MAX_REDIRECTS + 1):
                location = response.headers.get("location")
                if not 300 <= response.status < 400 or not location:
                    if frame is not None and not self._navigation_is_current(frame, navigation_token):
                        raise UnsafeDestination("Navigation was superseded")
                    await route.fulfill(response=response)
                    self._clear_navigation(frame, navigation_token)
                    return
                if hops == MAX_REDIRECTS:
                    raise UnsafeDestination("Too many redirects")
                url = urljoin(url, location)
                await self.check(url)
                if urlsplit(url).scheme not in {"http", "https"}:
                    raise UnsafeDestination("Only HTTP(S) redirects are allowed")
                if is_navigation and frame is not None:
                    if not self._navigation_is_current(frame, navigation_token):
                        raise UnsafeDestination("Navigation was superseded")
                    if redirect_count >= MAX_REDIRECTS:
                        raise UnsafeDestination("Too many redirects")
                    if request.method != "GET" and not (
                            request.method == "POST" and response.status in {301, 302, 303}):
                        raise UnsafeDestination(
                            "This navigation redirect would change or preserve an unsupported method")
                    # Do not match the next request URL: Chromium's WHATWG URL serialization
                    # can canonicalize a Location differently from Python. The next navigation
                    # on this frame consumes this pending budget; if the redirect is interrupted,
                    # a later navigation conservatively consumes it too.
                    self.navigation_redirects[frame] = NavigationRedirectState(
                        navigation_token, redirect_count + 1, awaiting_navigation=True)
                    await route.fulfill(status=200, content_type="text/html", body=redirect_page(url))
                    return
                if is_navigation and request.method not in {"GET", "HEAD"}:
                    raise UnsafeDestination("Cannot safely follow a popup navigation redirect")
                if request.method not in {"GET", "HEAD"}:
                    raise UnsafeDestination("Redirects of non-GET subresource requests are not followed")
                await _quietly(response.dispose())
                response = None
                response = await route.fetch(url=url, max_redirects=0)
        except UnsafeDestination:
            self._clear_navigation(frame, navigation_token)
            await route.abort("blockedbyclient")
        except Exception:  # noqa: BLE001 - a failed request is reported to the page like any network error
            self._clear_navigation(frame, navigation_token)
            await _quietly(route.abort("failed"))
        finally:
            if response is not None:
                await _quietly(response.dispose())

    def _navigation_is_current(self, frame: Any, token: object | None) -> bool:
        try:
            state = self.navigation_redirects.get(frame)
        except TypeError:
            return False
        return state is not None and state.token is token

    def _clear_navigation(self, frame: Any, token: object | None) -> None:
        if frame is not None and self._navigation_is_current(frame, token):
            self.navigation_redirects.pop(frame, None)


def redirect_page(url: str) -> str:
    target = json.dumps(url).replace("<", "\\u003c")
    return (f"<!doctype html><title>Redirecting</title><a href=\"{html.escape(url)}\">Continue</a>"
            f"<script>location.replace({target})</script>")


@dataclass
class BrowserSession:
    id: str
    project_id: str
    page: Any
    context: Any
    created_at: float = field(default_factory=time.time)
    last_used_at: float = field(default_factory=time.time)
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)

    def adopt(self, page: Any) -> None:
        """Follow links that open a new tab or window: the newest page becomes the session."""
        previous, self.page = self.page, page
        if previous is not page:
            asyncio.get_running_loop().create_task(_quietly(previous.close()))


async def _quietly(awaitable: Awaitable[Any]) -> None:
    with contextlib.suppress(Exception):
        await awaitable


PageFactory = Callable[[NetworkGuard], Awaitable[tuple[Any, Any]]]


class Chromium:
    """Launches headless Chromium once and opens an isolated context per session."""

    def __init__(self) -> None:
        self.playwright: Any = None
        self.browser: Any = None
        self.lock = asyncio.Lock()

    async def __call__(self, guard: NetworkGuard) -> tuple[Any, Any]:
        async with self.lock:
            if self.browser is None or not self.browser.is_connected():
                if self.playwright is None:
                    from playwright.async_api import async_playwright

                    self.playwright = await async_playwright().start()
                self.browser = await self.playwright.chromium.launch(
                    headless=True, args=["--disable-dev-shm-usage"])
        context = await self.browser.new_context(
            viewport=VIEWPORT, accept_downloads=False, service_workers="block",
            java_script_enabled=True)
        context.set_default_timeout(NAVIGATION_TIMEOUT_MS)
        await context.route("**/*", guard.route)
        context.on("dialog", lambda dialog: asyncio.get_running_loop().create_task(
            _quietly(dialog.dismiss())))
        return context, await context.new_page()

    async def stop(self) -> None:
        if self.browser is not None:
            await _quietly(self.browser.close())
        if self.playwright is not None:
            await _quietly(self.playwright.stop())


class SessionPool:
    def __init__(self, factory: PageFactory, guard: NetworkGuard | None = None, *,
                 max_sessions: int | None = None, idle_seconds: int | None = None):
        self.factory = factory
        self.guard = guard or NetworkGuard()
        self.max_sessions = max_sessions or _int_env("SI_BROWSER_MAX_SESSIONS", 4)
        self.idle_seconds = idle_seconds or _int_env("SI_BROWSER_IDLE_SECONDS", 900)
        self.sessions: dict[str, BrowserSession] = {}
        self.lock = asyncio.Lock()

    def owned(self, project_id: str, session_id: str) -> BrowserSession:
        item = self.sessions.get(session_id)
        # Another project's session is reported as missing so IDs cannot be probed.
        if item is None or not hmac.compare_digest(item.project_id, project_id):
            raise HTTPException(404, "Browser session not found")
        return item

    async def create(self, project_id: str, session_id: str | None = None) -> BrowserSession:
        async with self.lock:
            if session_id and (existing := self.sessions.get(session_id)):
                if existing.project_id != project_id:
                    raise HTTPException(409, "Browser session ID is in use")
                return existing
            if len(self.sessions) >= self.max_sessions:
                raise HTTPException(429, f"All {self.max_sessions} browser sessions are in use; "
                                         "close one first")
            context, page = await self.factory(self.guard)
            item = BrowserSession(session_id or str(uuid.uuid4()), project_id, page, context)
            if hasattr(context, "on"):
                context.on("page", item.adopt)
            self.sessions[item.id] = item
        return item

    async def close(self, item: BrowserSession) -> None:
        async with self.lock:
            self.sessions.pop(item.id, None)
        await _quietly(item.context.close())

    async def reap(self) -> None:
        cutoff = time.time() - self.idle_seconds
        for item in [item for item in self.sessions.values() if item.last_used_at < cutoff]:
            if not item.lock.locked():
                log.info("closing idle browser session %s", item.id)
                await self.close(item)

    async def shutdown(self) -> None:
        for item in list(self.sessions.values()):
            await self.close(item)

    async def run(self, item: BrowserSession, actions: list[dict[str, Any]]) -> str | None:
        """Run actions in order; stop at the first failure and return its description."""
        item.last_used_at = time.time()
        try:
            async with asyncio.timeout(BATCH_TIMEOUT):
                for index, action in enumerate(actions, 1):
                    try:
                        await self.perform(item, action)
                    except UnsafeDestination as exc:
                        return f"Action {index} ({action['type']}) was blocked: {exc}"
                    except Exception as exc:  # noqa: BLE001 - failures are reported to the caller
                        message = (str(exc).strip().splitlines() or [type(exc).__name__])[0]
                        return f"Action {index} ({action['type']}) failed: {message[:300]}"
        except TimeoutError:
            return "Actions timed out"
        finally:
            item.last_used_at = time.time()
        return None

    async def perform(self, item: BrowserSession, action: dict[str, Any]) -> None:
        page, kind = item.page, action["type"]
        mouse = page.mouse
        if kind == "click":
            button = action.get("button", "left")
            if button == "back":
                await page.go_back()
            elif button == "forward":
                await page.go_forward()
            else:
                await mouse.click(action["x"], action["y"],
                                  button="middle" if button == "wheel" else button)
        elif kind == "double_click":
            await mouse.dblclick(action["x"], action["y"])
        elif kind == "move":
            await mouse.move(action["x"], action["y"])
        elif kind == "drag":
            first, *rest = action["path"]
            await mouse.move(first["x"], first["y"])
            await mouse.down()
            for point in rest:
                await mouse.move(point["x"], point["y"], steps=5)
            await mouse.up()
        elif kind == "scroll":
            await mouse.move(action["x"], action["y"])
            await mouse.wheel(action.get("scroll_x", 0), action.get("scroll_y", 0))
            # Wheel events return before the page finishes scrolling.
            await asyncio.sleep(SCROLL_SETTLE)
        elif kind == "type":
            await page.keyboard.type(action["text"])
        elif kind == "keypress":
            await page.keyboard.press(key_combo(action["keys"]))
        elif kind == "wait":
            await asyncio.sleep(action.get("ms", 1_000) / 1000)
        elif kind == "navigate":
            url = action["url"]
            if urlsplit(url).scheme not in {"http", "https"}:
                raise UnsafeDestination("Only http and https URLs can be opened")
            await self.guard.check(url)
            await page.goto(url, wait_until="domcontentloaded")
        elif kind == "back":
            await page.go_back(wait_until="domcontentloaded")
        elif kind == "forward":
            await page.go_forward(wait_until="domcontentloaded")
        # "screenshot" needs no work: every response ends with a fresh screenshot.

    async def state(self, item: BrowserSession, *, screenshot: bool = True,
                    error: str | None = None, holding: bool = False) -> dict[str, Any]:
        """``holding``: the caller holds the session lock, so it is not busy with anyone else."""
        page = item.page
        title = ""
        image = None
        if screenshot:
            with contextlib.suppress(Exception):
                await page.wait_for_load_state("domcontentloaded", timeout=2_000)
        with contextlib.suppress(Exception):
            title = (await page.title())[:300]
        if screenshot:
            try:
                data = await page.screenshot(type="jpeg", quality=JPEG_QUALITY, timeout=5_000)
                image = "data:image/jpeg;base64," + base64.b64encode(data).decode("ascii")
            except Exception as exc:  # noqa: BLE001 - the state is still useful without it
                error = error or f"Screenshot failed: {str(exc)[:200]}"
        return {
            "id": item.id,
            "url": page.url[:2048],
            "title": title,
            "viewport": dict(VIEWPORT),
            "screenshot": image,
            "error": error,
            "busy": item.lock.locked() and not holding,
            "created_at": item.created_at,
            "last_used_at": item.last_used_at,
        }


@contextlib.asynccontextmanager
async def turn(item: BrowserSession) -> AsyncIterator[None]:
    """Hold the session for one batch; people and agents take turns."""
    try:
        async with asyncio.timeout(LOCK_WAIT):
            await item.lock.acquire()
    except TimeoutError:
        raise HTTPException(409, "The browser is busy with another batch; try again") from None
    try:
        yield
    finally:
        item.lock.release()


class SessionCreate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=64)
    id: str | None = Field(default=None, pattern=f"^{SESSION_ID}$")
    url: str | None = Field(default=None, max_length=8192)


class ActionBatch(BaseModel):
    model_config = ConfigDict(extra="forbid")
    project_id: str = Field(min_length=1, max_length=64)
    actions: list[dict[str, Any]] = Field(min_length=1, max_length=MAX_ACTIONS)

    @field_validator("actions")
    @classmethod
    def _valid(cls, value: list[dict[str, Any]]) -> list[dict[str, Any]]:
        return parse_actions(value)


def create_app(factory: PageFactory | None = None, guard: NetworkGuard | None = None,
               token: str | None = None, **limits: int) -> FastAPI:
    chromium = Chromium() if factory is None else None
    pool = SessionPool(factory or chromium, guard, **limits)  # type: ignore[arg-type]
    secret = os.getenv("SI_BROWSER_TOKEN", "") if token is None else token
    if not secret:
        raise RuntimeError("SI_BROWSER_TOKEN must be configured")
    if os.getenv("SI_ENV", "").strip().lower() == "production" and (
            len(secret) < MIN_SECRET_LENGTH or secret == DEMO_BROWSER_TOKEN):
        raise RuntimeError("SI_BROWSER_TOKEN must be a secret of at least 16 characters, "
                           "not the demo token")

    @contextlib.asynccontextmanager
    async def lifespan(_: FastAPI) -> AsyncIterator[None]:
        async def reaper() -> None:
            while True:
                await asyncio.sleep(30)
                await pool.reap()

        task = asyncio.create_task(reaper())
        try:
            yield
        finally:
            task.cancel()
            await pool.shutdown()
            if chromium is not None:
                await chromium.stop()

    def authorize(authorization: Annotated[str, Header()] = "") -> None:
        expected = "Bearer " + secret
        if secret and not hmac.compare_digest(authorization.encode(), expected.encode()):
            raise HTTPException(401, "Invalid browser service token")

    service = FastAPI(title="SI browser", lifespan=lifespan, docs_url=None, redoc_url=None,
                      openapi_url=None, dependencies=[Depends(authorize)])
    service.state.pool = pool
    def check_id(session_id: str) -> str:
        if not re.fullmatch(SESSION_ID, session_id):
            raise HTTPException(404, "Browser session not found")
        return session_id

    @service.get("/health")
    def health() -> dict[str, Any]:
        return {"status": "ok", "sessions": len(pool.sessions), "max_sessions": pool.max_sessions}

    @service.get("/sessions")
    async def sessions(project_id: Annotated[str, Query(max_length=64)]) -> list[dict[str, Any]]:
        items = [item for item in pool.sessions.values() if item.project_id == project_id]
        return [await pool.state(item, screenshot=False) for item in items]

    @service.post("/sessions", status_code=201)
    async def create(body: SessionCreate) -> dict[str, Any]:
        error = None
        try:
            item = await pool.create(body.project_id, body.id)
        except HTTPException:
            raise
        except Exception as exc:
            log.exception("browser launch failed")
            raise HTTPException(503, "Browser could not start") from exc
        async with turn(item):
            if body.url:
                error = await pool.run(item, [{"type": "navigate", "url": body.url}])
            return await pool.state(item, error=error, holding=True)

    @service.get("/sessions/{session_id}")
    async def get(session_id: str, project_id: Annotated[str, Query(max_length=64)],
                  screenshot: bool = True) -> dict[str, Any]:
        item = pool.owned(project_id, check_id(session_id))
        return await pool.state(item, screenshot=screenshot)

    @service.post("/sessions/{session_id}/actions")
    async def act(session_id: str, body: ActionBatch) -> dict[str, Any]:
        item = pool.owned(body.project_id, check_id(session_id))
        async with turn(item):
            error = await pool.run(item, body.actions)
            return await pool.state(item, error=error, holding=True)

    @service.delete("/sessions/{session_id}", status_code=204)
    async def close(session_id: str, project_id: Annotated[str, Query(max_length=64)]) -> Response:
        item = pool.owned(project_id, check_id(session_id))
        await pool.close(item)
        return Response(status_code=204)

    return service


def __getattr__(name: str) -> Any:
    # Build the app on first use so importing the module has no side effects (tests, tooling).
    if name == "app":
        globals()["app"] = application = create_app()
        return application
    raise AttributeError(name)
