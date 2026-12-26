import asyncio
import base64
import gc
import json
import weakref

import httpx2
import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError
from sqlalchemy import select

import si.agents.tools as agent_tools
import si.browser
import si.browser.server as browser_server
from si import main
from si.agents import AgentExecutor
from si.agents.tools import RegisteredTool, ToolResult, build_tools
from si.browser import BrowserClient, BrowserError, BrowserUnavailable, parse_actions
from si.browser.server import NetworkGuard, create_app, host_allowed, key_combo
from si.config import Settings
from si.db import Agent, Audit, Run, Span
from si.guardrails import Guardrails
from si.models import ChatRequest, ChatResponse, Gateway, Message, ToolCall, ToolSpec

TOKEN = "browser-token-for-tests"
IMAGE = "data:image/jpeg;base64," + base64.b64encode(b"\xff\xd8shot").decode()
PNG = "data:image/png;base64," + base64.b64encode(b"\x89PNGshot").decode()


class FakeMouse:
    def __init__(self, log):
        self.log = log

    async def click(self, x, y, button="left"):
        self.log.append(("click", x, y, button))

    async def dblclick(self, x, y):
        self.log.append(("dblclick", x, y))

    async def move(self, x, y, steps=1):
        self.log.append(("move", x, y))

    async def down(self):
        self.log.append(("down",))

    async def up(self):
        self.log.append(("up",))

    async def wheel(self, dx, dy):
        self.log.append(("wheel", dx, dy))


class FakeKeyboard:
    def __init__(self, log):
        self.log = log

    async def type(self, text):
        self.log.append(("type", text))

    async def press(self, combo):
        if combo == "Bogus":
            raise RuntimeError("Unknown key: \"Bogus\"\ncall log")
        self.log.append(("press", combo))


class FakePage:
    def __init__(self):
        self.log = []
        self.url = "about:blank"
        self.mouse = FakeMouse(self.log)
        self.keyboard = FakeKeyboard(self.log)

    async def goto(self, url, wait_until=None):
        self.log.append(("goto", url))
        self.url = url

    async def go_back(self, **_):
        self.log.append(("back",))

    async def go_forward(self, **_):
        self.log.append(("forward",))

    async def title(self):
        return "Example page"

    async def wait_for_load_state(self, *_, **__):
        return None

    async def screenshot(self, **options):
        assert options["type"] == "jpeg"
        return b"\xff\xd8shot"

    async def close(self):
        return None


class FakeContext:
    def __init__(self):
        self.closed = False

    def on(self, *_):
        return None

    async def close(self):
        self.closed = True


class Factory:
    def __init__(self):
        self.pages = []
        self.contexts = []

    async def __call__(self, guard):
        context, page = FakeContext(), FakePage()
        self.contexts.append(context)
        self.pages.append(page)
        return context, page


async def resolve(hostname, port):
    return {"10.0.0.5"} if hostname.startswith("internal.") else {"93.184.216.34"}


def guard():
    return NetworkGuard(("example.com", "*.example.org"), resolve)


@pytest.fixture
def factory():
    return Factory()


@pytest.fixture
def service(factory):
    return create_app(factory, guard(), token=TOKEN, max_sessions=2, idle_seconds=60)


@pytest.fixture
def browser(service):
    with TestClient(service, headers={"Authorization": "Bearer " + TOKEN}) as client:
        yield client


@pytest.fixture
def configured(monkeypatch, service):
    """Point the API and the computer tool at an in-process browser service."""
    transport = httpx2.ASGITransport(app=service)

    def client():
        return BrowserClient("http://browser", TOKEN, transport=transport)

    monkeypatch.setattr(main, "BrowserClient", client)
    monkeypatch.setattr(agent_tools, "BrowserClient", client)
    monkeypatch.setattr(si.browser, "BrowserClient", client)
    monkeypatch.setenv("SI_BROWSER_URL", "http://browser")
    return service


def test_actions_are_validated():
    actions = parse_actions([
        {"type": "click", "x": 1, "y": 2},
        {"type": "keypress", "keys": ["CTRL", "L"]},
        {"type": "drag", "path": [{"x": 1, "y": 1}, {"x": 5, "y": 5}]},
        {"type": "wait", "ms": 500},
    ])
    assert actions[0] == {"type": "click", "x": 1, "y": 2, "button": "left"}
    assert actions[3] == {"type": "wait", "ms": 500}
    for invalid in (
        [], [{"type": "screenshot"}] * 11, [{"type": "click", "x": -1, "y": 0}],
        [{"type": "click", "x": 1, "y": 1, "extra": True}], [{"type": "teleport"}],
        [{"type": "wait", "ms": 6000}, {"type": "wait", "ms": 6000}], "screenshot",
    ):
        with pytest.raises((ValueError, ValidationError)):
            parse_actions(invalid)


def test_key_names_and_host_patterns():
    assert key_combo(["CTRL", "A"]) == "Control+a"
    assert key_combo(["ENTER"]) == "Enter"
    assert key_combo(["A"]) == "A"
    assert key_combo(["cmd", "shift", "T"]) == "Meta+Shift+t"
    assert host_allowed("example.com", ("example.com",))
    assert host_allowed("a.b.example.org", ("*.example.org",))
    assert not host_allowed("example.org", ("*.example.org",))
    assert not host_allowed("evil-example.com", ("example.com",))
    assert host_allowed("anything.test", ("*",))
    assert not host_allowed("example.com", ())


async def test_network_guard_blocks_private_and_unlisted_destinations():
    check = guard().check
    await check("https://example.com/a")
    await check("data:text/html,hi")
    await check("about:blank")
    for url, message in (
        ("https://internal.example.org/", "Non-public"),
        ("https://other.test/", "SI_BROWSER_ALLOWED_HOSTS"),
        ("file:///etc/passwd", "HTTP"),
        ("https://" + "user:secret" + "@example.com/", "credentials"),
    ):
        with pytest.raises(ValueError, match=message):
            await check(url)


class FakeRoute:
    """A Playwright route whose responses are (status, Location) pairs by URL."""

    def __init__(self, url, responses, *, navigation=True, method="GET", frame=None,
                 frame_error=False, fetch_delay=0):
        self.request = FakeRequest(url, method, navigation,
                                   frame if frame is not None else FakeFrame(), frame_error)
        self.responses = responses
        self.fetch_delay = fetch_delay
        self.fetched = []
        self.response_objects = []
        self.result = None

    async def fetch(self, url=None, max_redirects=None):
        assert max_redirects == 0
        if self.fetch_delay:
            await asyncio.sleep(self.fetch_delay)
        url = url or self.request.url
        self.fetched.append(url)
        status, location = self.responses[url]
        response = FakeAPIResponse(status, location)
        self.response_objects.append(response)
        return response

    async def fulfill(self, response=None, **page):
        self.result = ("fulfill", response.status if response else page["body"])

    async def abort(self, reason="failed"):
        self.result = ("abort", reason)

    async def continue_(self):
        self.result = ("continue",)


class FakeRequest:
    def __init__(self, url, method, navigation, frame, frame_error):
        self.url = url
        self.method = method
        self._navigation = navigation
        self._frame = frame
        self._frame_error = frame_error

    def is_navigation_request(self):
        return self._navigation

    @property
    def frame(self):
        if self._frame_error:
            raise RuntimeError("popup frame is not available yet")
        return self._frame


class FakeFrame:
    pass


class FakeAPIResponse:
    def __init__(self, status, location):
        self.status = status
        self.headers = {"location": location} if location else {}
        self.disposed = False

    async def dispose(self):
        self.disposed = True


async def test_network_guard_checks_every_redirect():
    route = guard().route
    # Chromium would follow redirects without asking again, so SI checks each hop itself.
    private = FakeRoute("https://example.com/r", {"https://example.com/r": (302, "https://internal.example.org/")})
    await route(private)
    assert private.result == ("abort", "blockedbyclient")
    unlisted = FakeRoute("https://example.com/r", {"https://example.com/r": (301, "https://other.test/")},
                         navigation=False)
    await route(unlisted)
    assert unlisted.result == ("abort", "blockedbyclient")
    # An allowed navigation redirect becomes a new navigation, which is checked again.
    page = FakeRoute("https://example.com/r", {"https://example.com/r": (302, "/next?a=<b>")})
    await route(page)
    kind, body = page.result
    assert kind == "fulfill" and 'location.replace("https://example.com/next?a=\\u003cb>")' in body
    images = FakeRoute("https://example.com/i", {
        "https://example.com/i": (302, "https://a.example.org/i"),
        "https://a.example.org/i": (307, "https://a.example.org/j"),
        "https://a.example.org/j": (200, None),
    }, navigation=False)
    await route(images)
    assert images.result == ("fulfill", 200) and len(images.fetched) == 3
    assert all(response.disposed for response in images.response_objects)
    loop = FakeRoute("https://example.com/l", {"https://example.com/l": (302, "/l")}, navigation=False)
    await route(loop)
    assert loop.result == ("abort", "blockedbyclient") and len(loop.fetched) == 6
    assert all(response.disposed for response in loop.response_objects)
    posted = FakeRoute("https://example.com/p", {"https://example.com/p": (303, "/done")},
                       navigation=False, method="POST")
    await route(posted)
    assert posted.result == ("abort", "blockedbyclient")
    assert all(response.disposed for response in posted.response_objects)
    redirected_post = FakeRoute("https://example.com/p", {"https://example.com/p": (307, "/done")},
                                method="POST")
    await route(redirected_post)
    assert redirected_post.result == ("abort", "blockedbyclient")
    assert all(response.disposed for response in redirected_post.response_objects)
    blocked = FakeRoute("https://internal.example.org/", {})
    await route(blocked)
    assert blocked.result == ("abort", "blockedbyclient") and not blocked.fetched
    data = FakeRoute("data:text/html,hi", {})
    await route(data)
    assert data.result == ("continue",)


async def test_navigation_redirect_limit_persists_across_hops():
    network = guard()
    frame = FakeFrame()
    url = "https://example.com/0"
    routes = []
    for hop in range(browser_server.MAX_REDIRECTS + 1):
        location = f"https://EXAMPLE.com:443/a b/{hop + 1}"
        browser_url = f"https://example.com/a%20b/{hop + 1}"
        route = FakeRoute(url, {url: (302, location)}, frame=frame)
        routes.append(route)
        await network.route(route)
        url = browser_url

    assert [route.result[0] for route in routes] == [
        "fulfill",
    ] * browser_server.MAX_REDIRECTS + ["abort"]
    assert routes[-1].result == ("abort", "blockedbyclient")
    assert all(response.disposed for route in routes for response in route.response_objects)


async def test_navigation_budgets_are_scoped_and_frames_are_not_retained():
    network = guard()
    frame = FakeFrame()
    first_url = "https://example.com/0"
    second_url = "https://example.com/1"
    first = FakeRoute(first_url, {first_url: (302, second_url)}, frame=frame)
    await network.route(first)
    terminal = FakeRoute(second_url, {second_url: (200, None)}, frame=frame)
    await network.route(terminal)
    assert terminal.result == ("fulfill", 200)

    # A completed chain clears its state, so a later independent navigation starts fresh.
    start = "https://example.com/independent"
    target = "https://example.com/independent-next"
    independent = FakeRoute(start, {start: (302, target)}, frame=frame)
    await network.route(independent)
    assert independent.result[0] == "fulfill"
    independent_terminal = FakeRoute(target, {target: (200, None)}, frame=frame)
    await network.route(independent_terminal)
    assert independent_terminal.result == ("fulfill", 200)

    # A separate page sharing this guard has its own pending budget.
    other_frame = FakeFrame()
    other_start = "https://example.com/other"
    other_target = "https://example.com/other-next"
    other = FakeRoute(other_start, {other_start: (302, other_target)}, frame=other_frame)
    await network.route(other)
    assert other.result[0] == "fulfill"

    orphan = FakeFrame()
    orphan_ref = weakref.ref(orphan)
    orphan_route = FakeRoute("https://example.com/orphan", {
        "https://example.com/orphan": (302, "https://example.com/next"),
    }, frame=orphan)
    await network.route(orphan_route)
    del orphan_route, orphan
    gc.collect()
    assert orphan_ref() is None
    assert len(network.navigation_redirects) == 1
    assert network.navigation_redirects.get(other_frame) is not None


async def test_interrupted_navigation_redirect_conservatively_uses_pending_budget():
    network = guard()
    frame = FakeFrame()
    url = "https://example.com/0"
    for hop in range(browser_server.MAX_REDIRECTS):
        target = f"https://example.com/{hop + 1}"
        route = FakeRoute(url, {url: (302, target)}, frame=frame)
        await network.route(route)
        assert route.result[0] == "fulfill"
        url = target

    # If the script redirect is canceled, an unrelated navigation on that frame
    # conservatively consumes the pending budget rather than silently resetting it.
    independent_url = "https://example.com/independent"
    independent = FakeRoute(
        independent_url, {independent_url: (302, "https://example.com/independent-next")},
        frame=frame)
    await network.route(independent)
    assert independent.result == ("abort", "blockedbyclient")
    assert all(response.disposed for response in independent.response_objects)


async def test_popup_navigation_without_frame_still_follows_checked_redirects():
    url = "https://example.com/popup"
    target = "https://example.com/popup-final"
    route = FakeRoute(url, {url: (302, target), target: (200, None)}, frame_error=True)
    await guard().route(route)
    assert route.fetched == [url, target]
    assert route.result == ("fulfill", 200)
    assert all(response.disposed for response in route.response_objects)


async def test_navigation_state_is_cleared_for_non_http_and_superseded_hops():
    network = guard()
    frame = FakeFrame()
    start = "https://example.com/start"
    target = "https://example.com/target"
    redirect = FakeRoute(start, {start: (302, target)}, frame=frame)
    await network.route(redirect)
    assert network.navigation_redirects.get(frame) is not None

    data = FakeRoute("data:text/html,hi", {}, frame=frame)
    await network.route(data)
    assert data.result == ("continue",)
    assert network.navigation_redirects.get(frame) is None

    stale_url = "https://example.com/slow"
    stale_target = "https://example.com/slow-next"
    stale = FakeRoute(stale_url, {stale_url: (302, stale_target)}, frame=frame,
                      fetch_delay=0.01)
    pending = asyncio.create_task(network.route(stale))
    await asyncio.sleep(0)
    current_url = "https://example.com/current"
    current = FakeRoute(current_url, {current_url: (200, None)}, frame=frame)
    await network.route(current)
    await pending
    assert current.result == ("fulfill", 200)
    assert stale.result == ("abort", "blockedbyclient")
    assert all(response.disposed for response in stale.response_objects)
    assert network.navigation_redirects.get(frame) is None


async def test_busy_sessions_refuse_batches_instead_of_queueing(service, factory, monkeypatch):
    monkeypatch.setattr(browser_server, "LOCK_WAIT", 0.05)
    transport = httpx2.ASGITransport(app=service)
    async with httpx2.AsyncClient(transport=transport, base_url="http://browser",
                                  headers={"Authorization": "Bearer " + TOKEN}) as browser:
        session_id = (await browser.post("/sessions", json={"project_id": "p"})).json()["id"]
        lock = service.state.pool.sessions[session_id].lock
        await lock.acquire()
        busy = await browser.post(f"/sessions/{session_id}/actions", json={
            "project_id": "p", "actions": [{"type": "click", "x": 1, "y": 1}]})
        assert busy.status_code == 409 and "busy" in busy.json()["detail"]
        lock.release()
        await asyncio.sleep(0.1)
        # The refused batch never runs later.
        assert factory.pages[0].log == []


def test_service_requires_token_and_isolates_projects(service, factory):
    with TestClient(service) as anonymous:
        assert anonymous.get("/sessions", params={"project_id": "p"}).status_code == 401
        wrong = anonymous.get("/health", headers={"Authorization": "Bearer " + "wrong"})
        assert wrong.status_code == 401
    with TestClient(service, headers={"Authorization": "Bearer " + TOKEN}) as browser:
        created = browser.post("/sessions", json={"project_id": "p", "url": "https://example.com"})
        assert created.status_code == 201, created.text
        state = created.json()
        assert state["url"] == "https://example.com" and state["title"] == "Example page"
        assert state["screenshot"] == IMAGE and state["error"] is None
        assert state["viewport"] == {"width": 1280, "height": 800} and state["busy"] is False
        session_id = state["id"]
        assert browser.get(f"/sessions/{session_id}", params={"project_id": "q"}).status_code == 404
        assert browser.post(f"/sessions/{session_id}/actions", json={
            "project_id": "q", "actions": [{"type": "screenshot"}]}).status_code == 404
        assert browser.delete(f"/sessions/{session_id}", params={"project_id": "q"}).status_code == 404
        assert browser.get("/sessions", params={"project_id": "q"}).json() == []
        listed = browser.get("/sessions", params={"project_id": "p"}).json()
        assert [item["id"] for item in listed] == [session_id] and listed[0]["screenshot"] is None
        # Creating with an existing ID reuses the session; another project cannot claim it.
        again = browser.post("/sessions", json={"project_id": "p", "id": session_id})
        assert again.json()["id"] == session_id and len(factory.pages) == 1
        assert browser.post("/sessions", json={"project_id": "q", "id": session_id}).status_code == 409
        assert browser.post("/sessions", json={"project_id": "p"}).status_code == 201
        full = browser.post("/sessions", json={"project_id": "p"})
        assert full.status_code == 429 and "close one" in full.json()["detail"]
        assert browser.delete(f"/sessions/{session_id}", params={"project_id": "p"}).status_code == 204
        assert factory.contexts[0].closed
        assert browser.get(f"/sessions/{session_id}", params={"project_id": "p"}).status_code == 404


def test_service_runs_actions_and_reports_failures(browser, factory):
    session_id = browser.post("/sessions", json={"project_id": "p"}).json()["id"]
    page = factory.pages[0]
    state = browser.post(f"/sessions/{session_id}/actions", json={"project_id": "p", "actions": [
        {"type": "click", "x": 10, "y": 20},
        {"type": "click", "x": 10, "y": 20, "button": "wheel"},
        {"type": "click", "x": 0, "y": 0, "button": "back"},
        {"type": "double_click", "x": 3, "y": 4},
        {"type": "type", "text": "hello"},
        {"type": "keypress", "keys": ["CTRL", "A"]},
        {"type": "scroll", "x": 5, "y": 6, "scroll_y": 300},
        {"type": "drag", "path": [{"x": 1, "y": 1}, {"x": 9, "y": 9}]},
        {"type": "navigate", "url": "https://www.example.org/"},
        {"type": "forward"},
    ]}).json()
    assert state["error"] is None and state["screenshot"] == IMAGE and state["busy"] is False
    assert page.log == [
        ("click", 10, 20, "left"), ("click", 10, 20, "middle"), ("back",), ("dblclick", 3, 4),
        ("type", "hello"), ("press", "Control+a"), ("move", 5, 6), ("wheel", 0, 300),
        ("move", 1, 1), ("down",), ("move", 9, 9), ("up",), ("goto", "https://www.example.org/"),
        ("forward",),
    ]
    page.log.clear()
    blocked = browser.post(f"/sessions/{session_id}/actions", json={"project_id": "p", "actions": [
        {"type": "navigate", "url": "http://internal.example.org/admin"},
        {"type": "type", "text": "never typed"},
    ]}).json()
    assert blocked["error"] == ("Action 1 (navigate) was blocked: "
                                "Non-public network destinations are forbidden")
    assert page.log == [] and blocked["screenshot"] == IMAGE
    failed = browser.post(f"/sessions/{session_id}/actions", json={"project_id": "p", "actions": [
        {"type": "keypress", "keys": ["Bogus"]}]}).json()
    assert failed["error"] == 'Action 1 (keypress) failed: Unknown key: "Bogus"'
    invalid = browser.post(f"/sessions/{session_id}/actions", json={
        "project_id": "p", "actions": [{"type": "click"}]})
    assert invalid.status_code == 422


async def test_client_creates_missing_sessions_and_hides_token_errors(service):
    transport = httpx2.ASGITransport(app=service)
    client = BrowserClient("http://browser", TOKEN, transport=transport)
    state = await client.act("p", "run-1", [{"type": "screenshot"}], create=True)
    assert state["id"] == "run-1" and state["screenshot"] == IMAGE
    with pytest.raises(BrowserError) as missing:
        await client.act("p", "run-2", [{"type": "screenshot"}])
    assert missing.value.status == 404
    with pytest.raises(BrowserUnavailable) as rejected:
        await BrowserClient("http://browser", "wrong", transport=transport).sessions("p")
    assert rejected.value.status == 503 and "wrong" not in rejected.value.detail
    with pytest.raises(BrowserUnavailable):
        await BrowserClient("", TOKEN).sessions("p")


def test_browser_session_api(client, configured):
    created = client.post("/v1/browser-sessions", json={"url": "https://example.com"})
    assert created.status_code == 201, created.text
    session_id = created.json()["id"]
    listed = client.get("/v1/browser-sessions", headers={"x-api-key": "viewer"}).json()
    assert listed["configured"] and [item["id"] for item in listed["data"]] == [session_id]
    viewer_act = client.post(f"/v1/browser-sessions/{session_id}/actions",
                             json={"actions": [{"type": "screenshot"}]},
                             headers={"x-api-key": "viewer"})
    assert viewer_act.status_code == 403
    acted = client.post(f"/v1/browser-sessions/{session_id}/actions",
                        json={"actions": [{"type": "click", "x": 5, "y": 5}]})
    assert acted.status_code == 200 and acted.json()["screenshot"] == IMAGE
    invalid = client.post(f"/v1/browser-sessions/{session_id}/actions",
                          json={"actions": [{"type": "click", "x": "left"}]})
    assert invalid.status_code == 422
    other = {"x-api-key": "other"}
    assert client.get(f"/v1/browser-sessions/{session_id}", headers=other).status_code == 404
    assert client.get("/v1/browser-sessions", headers=other).json()["data"] == []
    assert client.get("/v1/browser-sessions/bad%20id").status_code == 422
    assert client.delete(f"/v1/browser-sessions/{session_id}").status_code == 204
    assert client.get(f"/v1/browser-sessions/{session_id}").status_code == 404
    actions = [item["action"] for item in client.get("/v1/audit").json()]
    assert "browser_session.create" in actions and "browser_session.close" in actions


def test_browser_session_api_without_service(client, monkeypatch):
    monkeypatch.delenv("SI_BROWSER_URL", raising=False)
    assert client.get("/v1/browser-sessions").json() == {"data": [], "configured": False}
    unavailable = client.post("/v1/browser-sessions", json={})
    assert unavailable.status_code == 503 and "SI_BROWSER_URL" in unavailable.json()["detail"]
    agent = client.post("/v1/agents", json={"name": "Browser", "tools": ["computer"]}).json()
    run = client.post(f"/v1/agents/{agent['id']}/runs",
                      json={"input": "hi", "browser_session_id": "abc", "background": False})
    assert run.status_code == 503


def test_mock_agent_drives_the_shared_browser(client, configured, database):
    session_id = client.post("/v1/browser-sessions", json={}).json()["id"]
    agent = client.post("/v1/agents", json={"name": "Browser", "tools": ["computer"]}).json()
    missing = client.post(f"/v1/agents/{agent['id']}/runs",
                          json={"input": "hi", "browser_session_id": "missing", "background": False})
    assert missing.status_code == 422
    run = client.post(f"/v1/agents/{agent['id']}/runs", json={
        "input": "Open https://example.com/docs.", "browser_session_id": session_id,
        "background": False,
    }).json()
    assert run["status"] == "waiting_approval", run.get("error")
    assert run["browser_session_id"] == session_id
    assert run["pending_tool"]["arguments"] == {
        "actions": [{"type": "navigate", "url": "https://example.com/docs"}]}
    done = client.post(f"/v1/runs/{run['id']}/approve", json={"approved": True}).json()
    assert done["status"] == "completed", done.get("error")
    assert "https://example.com/docs" in done["output"]
    tool_message = done["messages"][-2]
    assert tool_message["role"] == "tool" and tool_message["images"] == [IMAGE]
    result = next(event for event in done["events"] if event["type"] == "tool_result")
    assert result["data"]["screenshot"] is True and "base64" not in json.dumps(result)
    state = client.get(f"/v1/browser-sessions/{session_id}").json()
    assert state["url"] == "https://example.com/docs"
    with database() as session:
        spans = session.scalars(select(Span).where(Span.run_id == run["id"])).all()
        assert spans and all("base64" not in json.dumps(span.inputs) for span in spans)
        assert session.scalar(select(Audit.action).where(Audit.resource_id == session_id))


def test_runs_without_a_session_use_one_named_after_the_run(client, configured):
    agent = client.post("/v1/agents", json={"name": "Browser", "tools": ["computer"]}).json()
    run = client.post(f"/v1/agents/{agent['id']}/runs",
                      json={"input": "Look at the page", "background": False}).json()
    assert run["pending_tool"]["arguments"] == {"actions": [{"type": "screenshot"}]}
    done = client.post(f"/v1/runs/{run['id']}/approve", json={"approved": True}).json()
    assert done["status"] == "completed", done.get("error")
    assert done["events"][-3]["type"] == "tool_result"
    # The run's own browser closes with the run; shared ones stay open (see above).
    assert client.get(f"/v1/browser-sessions/{run['id']}").status_code == 404


class ScriptedGateway:
    def __init__(self, responses):
        self.responses = iter(responses)
        self.requests = []

    async def chat(self, request):
        self.requests.append(request)
        return next(self.responses)


def computer_call(call_id):
    return ChatResponse(content="", model="mock", tool_calls=[ToolCall(
        id=call_id, name="computer", arguments={"actions": [{"type": "screenshot"}]})])


async def test_executor_keeps_only_the_latest_screenshot(database):
    shots = iter([IMAGE, PNG])

    async def computer(arguments):
        return ToolResult({"url": "https://example.com"}, [next(shots)])

    spec = ToolSpec(name="computer", description="browser",
                    parameters={"type": "object"}, sensitive=False)
    gateway = ScriptedGateway([computer_call("c1"), computer_call("c2"),
                               ChatResponse(content="done", model="mock")])
    with database() as session:
        session.add(Agent(id="browser-agent", project_id="test-one", name="B", tools=["computer"]))
        run = Run(project_id="test-one", agent_id="browser-agent", input="go")
        session.add(run)
        session.commit()
        result = await AgentExecutor(
            session, gateway, tools={"computer": RegisteredTool(spec, computer)}).run(run.id)
        assert result.status == "completed", result.error
        assert [message.get("images") for message in result.messages if message["role"] == "tool"] \
            == [None, [PNG]]
        assert gateway.requests[1].messages[-1].images == [IMAGE]
        assert [m.images for m in gateway.requests[2].messages if m.role == "tool"] == [None, [PNG]]


async def test_computer_tool_requires_a_browser_session(database):
    with database() as session:
        tools = await build_tools(session, None, "test-one", [], ["computer"])
        assert tools["computer"].spec.sensitive
        with pytest.raises(ValueError, match="browser session"):
            await tools["computer"].call({"actions": [{"type": "screenshot"}]})


def test_images_are_validated_and_excluded_from_estimates():
    assert Message(role="tool", content="x", images=[IMAGE]).images == [IMAGE]
    for image in ("https://example.com/a.png", "data:image/svg+xml;base64,PHN2Zz4=",
                  "data:image/png;base64,not base64!"):
        with pytest.raises(ValidationError):
            Message(role="user", content="x", images=[image])
    big = "data:image/jpeg;base64," + "A" * 100_000
    request = ChatRequest(messages=[Message(role="tool", content="x", tool_call_id="1", images=[big])])
    # 100 KB of base64 would exceed a 16,000-token budget; the image counts as 1,600 tokens.
    Guardrails().check_request(request)


def test_chat_api_rejects_images(client):
    response = client.post("/v1/chat/completions", json={"model": "mock", "messages": [
        {"role": "user", "content": "hi", "images": [IMAGE]}]})
    assert response.status_code == 422


def image_request():
    return ChatRequest(messages=[
        Message(role="system", content="sys"),
        Message(role="user", content="look", images=[PNG]),
        Message(role="assistant", content="", tool_calls=[
            ToolCall(id="c1", name="computer", arguments={"actions": [{"type": "screenshot"}]})]),
        Message(role="tool", content='{"url": "u"}', tool_call_id="c1", images=[IMAGE]),
    ])


@pytest.mark.parametrize("provider", ["openai", "compatible"])
def test_openai_payload_sends_screenshots_after_tool_results(provider):
    messages = Gateway()._payload(image_request(), provider, "model")["messages"]
    assert messages[1]["content"] == [
        {"type": "text", "text": "look"}, {"type": "image_url", "image_url": {"url": PNG}}]
    assert messages[3] == {"role": "tool", "content": '{"url": "u"}', "tool_call_id": "c1"}
    assert messages[4]["role"] == "user"
    assert messages[4]["content"][1] == {"type": "image_url", "image_url": {"url": IMAGE}}


def test_ergo_payload_drops_images():
    messages = Gateway()._payload(image_request(), "ergo", "model")["messages"]
    assert len(messages) == 4 and "base64" not in json.dumps(messages)
    assert "Images omitted" in messages[1]["content"]


def test_anthropic_and_gemini_payloads_inline_screenshots():
    anthropic = Gateway()._payload(image_request(), "anthropic", "model")["messages"]
    assert anthropic[0]["content"][1] == {"type": "image", "source": {
        "type": "base64", "media_type": "image/png", "data": PNG.split(",")[1]}}
    result = anthropic[2]["content"][0]
    assert result["type"] == "tool_result" and result["content"][1]["source"]["media_type"] == "image/jpeg"
    gemini = Gateway()._payload(image_request(), "gemini", "model")["contents"]
    assert gemini[0]["parts"][1] == {"inlineData": {"mimeType": "image/png", "data": PNG.split(",")[1]}}
    assert gemini[2]["parts"][1]["inlineData"]["mimeType"] == "image/jpeg"


def test_production_requires_a_browser_token(monkeypatch):
    monkeypatch.setenv("SI_ENV", "production")
    monkeypatch.setenv("SI_BROWSER_URL", "http://browser:8100")
    monkeypatch.setenv("SI_BROWSER_TOKEN", "short")
    assert any("SI_BROWSER_TOKEN" in problem for problem in Settings().problems())
    monkeypatch.setenv("SI_BROWSER_TOKEN", "si-local-browser-token")
    assert any("SI_BROWSER_TOKEN" in problem for problem in Settings().problems())
    monkeypatch.setenv("SI_BROWSER_TOKEN", "x" * 32)
    assert not any("SI_BROWSER_TOKEN" in problem for problem in Settings().problems())
    for token in ("short", "si-local-browser-token"):
        with pytest.raises(RuntimeError, match="SI_BROWSER_TOKEN"):
            create_app(Factory(), token=token)


def test_browser_service_requires_a_token_in_every_environment(monkeypatch):
    monkeypatch.delenv("SI_ENV", raising=False)
    monkeypatch.delenv("SI_BROWSER_TOKEN", raising=False)
    with pytest.raises(RuntimeError, match="SI_BROWSER_TOKEN"):
        create_app(Factory())
    with pytest.raises(RuntimeError, match="SI_BROWSER_TOKEN"):
        create_app(Factory(), token="")


async def test_computer_tool_only_recreates_run_owned_browser_sessions(database, monkeypatch):
    calls = []

    async def act(self, project_id, session_id, actions, *, create=False):
        calls.append((session_id, create))
        if create:
            return {"url": None, "title": None}
        raise BrowserError(404, "Browser session not found")

    monkeypatch.setattr(BrowserClient, "act", act)
    with database() as session:
        session.add(Agent(
            id="browser-owner", project_id="test-one", name="Browser", tools=["computer"],
        ))
        owned_run = Run(project_id="test-one", agent_id="browser-owner", input="go")
        session.add(owned_run)
        session.flush()

        owned_tools = await build_tools(
            session, None, "test-one", [], ["computer"], browser_session_id=owned_run.id,
            create_browser_session=True,
        )
        await owned_tools["computer"].call({"actions": [{"type": "screenshot"}]})
        assert calls[-1] == (owned_run.id, True)

        shared_run = Run(
            project_id="test-one", agent_id="browser-owner", input="go",
            browser_session_id=owned_run.id,
        )
        session.add(shared_run)
        session.flush()
        shared_tools = await build_tools(
            session, None, "test-one", [], ["computer"],
            browser_session_id=shared_run.browser_session_id, create_browser_session=False,
        )
        with pytest.raises(BrowserError, match="Browser session not found"):
            await shared_tools["computer"].call({"actions": [{"type": "screenshot"}]})
        assert calls[-1] == (owned_run.id, False)
