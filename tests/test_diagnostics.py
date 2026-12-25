"""What a user can learn from a check, without exporting network details."""

import json
import ssl
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

import pytest

from custom_components.netcraze_dns import monitor as m
from custom_components.netcraze_dns.sensor import DNSSensorEntity

OLD, NEW = "1.1.1.1", "8.8.8.8"
CFG = dict(
    router="192.168.0.1",
    hostname="private.example.org",
    username="private-user",
    password="supersecret",
    scheme="https",
    path="/hidden?key=private",
    marker="private-marker",
    asset="/private-file",
    candidates=NEW,
    discover=False,
    apply=False,
)


def response(status, body=b"private-marker"):
    async def chunks(size):
        if body:
            yield body

    ctx = MagicMock()
    resp = ctx.__aenter__.return_value
    resp.status = status
    resp.content.iter_chunked = lambda _: chunks(8192)
    return ctx


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "responses,stage,reason,code",
    [
        ([TimeoutError("secret")], "page", "timeout", None),
        ([ssl.SSLError("secret")], "page", "tls_error", None),
        ([OSError("secret")], "page", "connection_error", None),
        ([response(302)], "page", "http_status", 302),
        ([response(200, b"")], "page", "empty_body", 200),
        ([response(200, b"other")], "page", "marker_missing", 200),
        ([response(200), response(404)], "asset", "http_status", 404),
        ([response(200), TimeoutError()], "asset", "timeout", None),
    ],
)
async def test_probe_explains_failure(responses, stage, reason, code):
    web = MagicMock()
    web.get.side_effect = responses
    outcome = await m.probe(web, CFG, OLD)
    assert not outcome
    assert (outcome.stage, outcome.reason, outcome.http_status) == (stage, reason, code)
    assert "secret" not in repr(outcome)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "dns,state,addresses",
    [
        ({OLD}, "answer", [OLD]),
        (set(), "empty", []),
        (TimeoutError(), "error", []),
    ],
)
async def test_preview_reports_real_dns_and_retries(
    guard, monkeypatch, dns, state, addresses
):
    router = SimpleNamespace(current=AsyncMock(return_value=(OLD,)))
    web = MagicMock()
    web.get.side_effect = [TimeoutError(), TimeoutError(), response(200), response(200)]
    monkeypatch.setattr(m, "router_dns", AsyncMock(side_effect=[dns]))
    result = await m.check(CFG, router, web, guard)
    assert result["status"] == "proposed"
    assert result["dns_status"] == state and result["dns_ips"] == addresses
    assert result["stage"] == "page" and result["reason"] == "timeout"
    assert result["_checks"][0]["attempts"] == 2
    assert result["_checks"][1]["ip"] == NEW
    assert result["pinned_count"] == 1
    assert not guard.path.exists()


@pytest.mark.asyncio
async def test_no_candidate_has_dns_and_rejected_reason(guard, monkeypatch):
    router = SimpleNamespace(current=AsyncMock(return_value=(OLD,)))
    web = MagicMock()
    web.get.side_effect = [response(403), response(403)]
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={OLD}))
    result = await m.check(CFG | {"avoid": NEW}, router, web, guard)
    assert result["status"] == "no_candidate" and result["dns_ips"] == [OLD]
    assert result["http_status"] == 403
    assert result["_checks"][-1]["reason"] == "excluded"


@pytest.mark.asyncio
async def test_protected_no_dns_query(guard, monkeypatch):
    router = SimpleNamespace(current=AsyncMock(return_value=("192.168.0.5",)))
    monkeypatch.setattr(m, "router_dns", AsyncMock())
    result = await m.check(CFG, router, None, guard)
    assert result["status"] == "protected" and result["dns_status"] == "not_checked"
    m.router_dns.assert_not_awaited()


@pytest.mark.asyncio
async def test_anonymous_export_and_sensor_limits(guard, monkeypatch):
    from custom_components.netcraze_dns.diagnostics import (
        async_get_config_entry_diagnostics,
    )

    router = SimpleNamespace(current=AsyncMock(return_value=(OLD,)))
    web = MagicMock()
    web.get.side_effect = [
        response(200),
        response(404),
        response(200),
        response(404),
        response(200),
        response(200),
    ]
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={OLD}))
    result = await m.check(CFG, router, web, guard)
    entry = SimpleNamespace(
        data=CFG,
        options={},
        title=CFG["hostname"],
        unique_id=CFG["router"],
        runtime_data=SimpleNamespace(data=result),
    )
    attrs = DNSSensorEntity(entry).extra_state_attributes
    assert "_checks" not in attrs and attrs["stage"] == "asset"
    data = await async_get_config_entry_diagnostics(None, entry)
    assert data["checks"][0]["http_status"] == 404 and data["checks"][1]["ok"]
    for secret in [OLD, NEW, CFG["router"], "private", "supersecret", "hidden"]:
        assert secret not in json.dumps(data)


@pytest.mark.asyncio
async def test_missing_local_dns_name_is_empty(monkeypatch):
    reply = MagicMock(flags=0)
    reply.rcode.return_value = m.dns.rcode.NXDOMAIN
    monkeypatch.setattr(m.dns.asyncquery, "udp", AsyncMock(return_value=reply))
    assert await m.router_dns(CFG["router"], CFG["hostname"]) == set()


@pytest.mark.parametrize(
    "item,keyword",
    [
        ({"reason": "marker_missing"}, "текст"),
        ({"reason": "http_status", "http_status": 302}, "перенаправлен"),
        ({"reason": "tls_error"}, "сертификат"),
        ({"reason": "http_status", "stage": "asset", "http_status": 404}, "файл"),
        ({"reason": "excluded"}, "исключен"),
    ],
)
def test_next_action_is_specific(item, keyword):
    from custom_components.netcraze_dns.summary import describe

    data = {"status": "no_candidate", **item}
    assert keyword in describe(data, True).lower()
    assert describe(data, False).isascii()
