from unittest.mock import AsyncMock

import aiohttp
import pytest
from aiohttp import web
from aiohttp.test_utils import TestServer

from custom_components.netcraze_dns import monitor as m
from custom_components.netcraze_dns.router import (
    LoginError,
    Router,
    RouterError,
    router_session,
    static_ips,
)

OLD = "1.1.1.1"
NEW = "8.8.8.8"
HOST = "example.org"
CONFIG = dict(
    router="192.168.0.1",
    tls=False,
    hostname=HOST,
    scheme="https",
    path="/",
    discover=True,
    apply=False,
)


def reply(ip):
    value = f"static_a = {HOST} {ip} 0\n" if ip else ""
    return {
        "proxy-status": [
            {
                "proxy-name": "System",
                "proxy-config": "rpc_port = 54321\ndns_server = 8.8.8.8 example.org\n"
                + value,
            }
        ]
    }


@pytest.mark.parametrize(
    "change",
    [
        {"router": "127.0.0.1"},
        {"router": "8.8.8.8"},
        {"hostname": "abc.net\nsystem reboot"},
        {"hostname": "foo.com;xx"},
        {"hostname": "127.0.0.1"},
        {"path": "//other.org"},
        {"asset": "/foo\r\nX: value"},
        {"candidates": "169.254.169.254"},
        {"discover": False},
        {"avoid": "example.org"},
        {"hostname": "test.internal"},
        {"candidates": CONFIG["router"]},
    ],
)
def test_invalid(change):
    with pytest.raises(ValueError):
        m.validate(CONFIG | change)


def test_private_manual():
    m.validate(
        CONFIG
        | {
            "discover": False,
            "candidates": "192.168.0.5, 10.0.0.2",
            "hostname": "test.lan",
        }
    )


def test_system_profile():
    assert static_ips(reply(OLD), HOST) == (OLD,)
    assert static_ips(reply(None), HOST) == ()
    with pytest.raises(RouterError):
        static_ips({}, HOST)
    multi = reply(OLD)
    multi["proxy-status"][0]["proxy-config"] += f"static_a = {HOST} {NEW} 0"
    assert static_ips(multi, HOST) == (OLD, NEW)


class Fake:
    def __init__(self, ip=OLD):
        self.ip = ip
        self.saved = []
        self.changes = []

    async def current(self):
        return (self.ip,) if self.ip else ()

    async def replace(self, old, new):
        assert await self.current() == old
        self.ip = new[0] if new else None
        self.changes.append(self.ip)
        self.recoverable = (new,)
        return new

    async def save(self):
        self.saved.append(self.ip)


@pytest.fixture
def fake(monkeypatch):
    router = Fake()

    async def resolve(ip, host):
        return {router.ip} if host == HOST else {OLD}

    monkeypatch.setattr(m, "router_dns", resolve)
    monkeypatch.setattr(m, "discover", AsyncMock(return_value=m.Discovery([NEW], True)))
    monkeypatch.setattr(m, "probe", AsyncMock(return_value=m.Probe()))
    return router


@pytest.mark.asyncio
async def test_healthy_and_follow(fake, guard):
    assert (await m.check(CONFIG, fake, None, guard))["status"] == "healthy"
    m.discover.assert_not_called()
    assert (await m.check(CONFIG | {"follow": True}, fake, None, guard))[
        "status"
    ] == "proposed"
    assert not fake.changes


@pytest.mark.asyncio
async def test_conflict(fake, guard):
    c = CONFIG | {"apply": True, "avoid": "other.org, 9.0.0.0/8"}
    assert (await m.check(c, fake, None, guard))["status"] == "updated"
    assert fake.ip == NEW and fake.saved == [NEW]
    assert (await m.check(c, fake, None, guard))["status"] == "healthy"
    assert fake.changes == [NEW]


@pytest.mark.asyncio
async def test_manual_only(fake, guard):
    fake.ip = None
    c = CONFIG | {
        "apply": True,
        "discover": False,
        "candidates": OLD + "," + NEW,
        "avoid": "1.1.0.0/16",
    }
    assert (await m.check(c, fake, None, guard))["status"] == "updated"
    m.discover.assert_not_called()
    assert fake.ip == NEW


@pytest.mark.asyncio
async def test_no_candidate(fake, guard):
    m.probe.return_value = m.Probe(reason="timeout")
    assert (await m.check(CONFIG | {"apply": True}, fake, None, guard))[
        "status"
    ] == "no_candidate"
    assert fake.changes == []


@pytest.mark.asyncio
async def test_rollback(fake, guard):
    m.probe.side_effect = [m.Probe(reason="timeout")] * 2 + [
        m.Probe(),
        m.Probe(reason="timeout"),
    ]
    assert (await m.check(CONFIG | {"apply": True}, fake, None, guard))[
        "status"
    ] == "rolled_back"
    assert fake.changes == [NEW, OLD]
    assert not fake.saved


@pytest.mark.asyncio
async def test_failed_save(fake):
    fake.save = AsyncMock(side_effect=[TimeoutError, None])
    result = await m.transaction(fake, (OLD,), (NEW,), AsyncMock(return_value=True))
    assert result == "rolled_back" and fake.ip == OLD and fake.save.await_count == 2


@pytest.mark.asyncio
async def test_external_edit_not_overwritten(fake):
    async def external(ip):
        fake.ip = "9.9.9.9"
        return False

    assert await m.transaction(fake, (OLD,), (NEW,), external) == "rollback_failed"
    assert fake.ip == "9.9.9.9"


@pytest.mark.asyncio
async def test_discovery(monkeypatch):
    async def answer(request):
        assert request.query["name"] == HOST
        return web.json_response(
            {
                "Status": 0,
                "Answer": [
                    {"type": 1, "data": x}
                    for x in ("10.0.0.1", "127.0.0.1", "224.0.0.1", NEW, NEW)
                ],
            }
        )

    app = web.Application()
    app.router.add_get("/answer", answer)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        monkeypatch.setattr(
            m, "DOH", [str(server.make_url("/fail")), str(server.make_url("/answer"))]
        )
        assert await m.discover(session, HOST) == m.Discovery([NEW], False)


@pytest.mark.asyncio
async def test_http_asset():
    async def home(request):
        assert request.host == f"{HOST}:{server.port}"
        return web.Response(text="Welcome")

    async def redirect(request):
        raise web.HTTPFound("/")

    app = web.Application()
    app.router.add_get("/", home)
    app.router.add_get("/redirect", redirect)
    async with TestServer(app) as server, aiohttp.ClientSession() as session:
        c = CONFIG | {"scheme": "http", "port": server.port}
        assert not await m.probe(session, c | {"marker": "Absent"}, server.host)
        assert not await m.probe(
            session, c | {"marker": "Welcome", "asset": "/main.js"}, server.host
        )
        assert not await m.probe(session, c | {"path": "/redirect"}, server.host)
        assert await m.probe(session, c, server.host)


@pytest.mark.asyncio
async def test_protocol():
    calls = []
    ok = {"status": [{"status": "message"}]}
    replies = iter(
        [
            reply(OLD),
            reply(OLD),
            ok,
            reply(OLD + " 0\nstatic_a = example.org " + NEW),
            reply(OLD + " 0\nstatic_a = example.org " + NEW),
            ok,
            reply(NEW),
            ok,
            {"status": [{"status": "error"}]},
        ]
    )

    async def auth(request):
        if request.method == "GET":
            resp = web.Response(
                status=401, headers={"X-NDM-Realm": "test", "X-NDM-Challenge": "nonce"}
            )
            resp.set_cookie("session", "fixture")
            return resp
        data = await request.json()
        assert data["password"] != "fixture" and len(data["password"]) == 64
        return web.Response(status=200 if data["login"] == "user" else 401)

    async def parse(request):
        assert request.cookies.get("session") == "fixture"
        calls.append(await request.json())
        return web.json_response(next(replies))

    app = web.Application()
    app.router.add_route("*", "/auth", auth)
    app.router.add_post("/rci/parse", parse)
    async with TestServer(app) as server, router_session() as private:
        router = Router(private, CONFIG)
        router.base = str(server.make_url("/")).rstrip("/")
        await router.login("user", "fixture")
        await router.replace((OLD,), (NEW,))
        await router.save()
        with pytest.raises(RouterError):
            await router.save()
        assert calls[:8] == [
            "show dns-proxy",
            "show dns-proxy",
            "ip host example.org 8.8.8.8",
            "show dns-proxy",
            "show dns-proxy",
            "no ip host example.org 1.1.1.1",
            "show dns-proxy",
            "system configuration save",
        ]
        with pytest.raises(LoginError):
            await router.login("unknown", "fixture")


@pytest.mark.asyncio
async def test_one_transient_failure(fake, guard):
    m.probe.side_effect = [m.Probe(reason="timeout"), m.Probe()]
    assert (await m.check(CONFIG | {"apply": True}, fake, None, guard))[
        "status"
    ] == "healthy"
    assert not fake.changes


@pytest.mark.asyncio
async def test_unresolved_exclusion_blocks_writes(fake, guard, monkeypatch):
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value=set()))
    with pytest.raises(RouterError):
        await m.check(
            CONFIG | {"apply": True, "avoid": "missing.example.org"}, fake, None, guard
        )
    assert not fake.changes


@pytest.mark.asyncio
async def test_recover_between_remove_and_add(fake):
    real = fake.replace

    async def replace(old, new):
        if new == (NEW,):
            fake.recoverable = ((),)
            fake.ip = None
            raise TimeoutError
        return await real(old, new)

    fake.replace = replace
    assert await m.transaction(fake, (OLD,), (NEW,), AsyncMock()) == "rolled_back"
    assert fake.ip == OLD and not fake.saved
