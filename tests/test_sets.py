from unittest.mock import AsyncMock

import pytest

from custom_components.netcraze_dns import monitor as m
from custom_components.netcraze_dns.router import Router

A, B, C, D = "1.1.1.1", "8.8.8.8", "9.9.9.9", "8.8.4.4"
HOST = "media.example.org"
CFG = dict(
    hostname=HOST,
    router="192.168.0.1",
    tls=False,
    scheme="https",
    path="/",
    max_active=2,
    apply=True,
    discover=False,
    candidates=f"{A},{B},{C}",
)


class Device(Router):
    def __init__(self, records):
        super().__init__(None, CFG)
        self.records = records
        self.writes = []
        self.saved = []

    async def _execute(self, command):
        if command == "show dns-proxy":
            lines = ["profile = System"]
            for host, ips in self.records.items():
                lines.extend(f"static_a = {host} {ip} 0" for ip in ips)
            return {
                "proxy-status": [
                    {"proxy-name": "System", "proxy-config": "\n".join(lines)}
                ]
            }
        if command == "system configuration save":
            self.saved.append(list(self.records[self.host]))
            return
        self.writes.append(command)
        host, ip = command.split()[-2:]
        if command.startswith("no "):
            self.records[host].remove(ip)
        else:
            self.records[host].append(ip)


@pytest.fixture
def device(monkeypatch):
    r = Device({HOST: [A], "other.example.org": [D]})

    async def dns(_, host):
        return set(r.records[host][-1:])

    monkeypatch.setattr(m, "router_dns", dns)
    monkeypatch.setattr(m, "probe", AsyncMock(return_value=True))
    return r


@pytest.mark.asyncio
async def test_hopper_and_domains(device):
    preview = await m.check(CFG | {"apply": False}, device, None)
    assert preview["candidate_ips"] == [A, B] and not device.writes
    result = await m.check(CFG, device, None)
    assert result["status"] == "updated" and result["dns_ips"] == [B]
    assert device.records[HOST] == [A, B] and device.saved == [[A, B]]
    assert (await m.check(CFG, device, None))["status"] == "healthy"
    assert device.writes == [f"ip host {HOST} {B}"]
    device.host = "other.example.org"
    await m.check(CFG | {"hostname": device.host, "candidates": C}, device, None)
    assert device.records == {HOST: [A, B], device.host: [D, C]}


@pytest.mark.asyncio
async def test_follow_and_filter(device, monkeypatch):
    device.records[HOST] = [A, B]
    monkeypatch.setattr(m, "discover", AsyncMock(return_value=[B, C, D]))
    result = await m.check(
        CFG | {"discover": True, "candidates": "", "follow": True, "avoid": D},
        device,
        None,
    )
    assert result["status"] == "updated" and device.records[HOST] == [B, C]
    assert device.writes == [f"ip host {HOST} {C}", f"no ip host {HOST} {A}"]


@pytest.mark.asyncio
async def test_strict_rollback(device):
    result = await m.check(CFG | {"strict_dns": True}, device, None)
    assert result["status"] == "rolled_back" and device.records[HOST] == [A]
    assert not device.saved


@pytest.mark.asyncio
async def test_partial_write(device):
    execute = device._execute

    async def failure(command):
        data = await execute(command)
        if command == f"ip host {HOST} {C}":
            raise TimeoutError
        return data

    device._execute = failure
    result = await m.check(CFG | {"max_active": 3}, device, None)
    assert result["status"] == "rolled_back" and device.records[HOST] == [A]
    assert not device.saved


@pytest.mark.asyncio
async def test_unknown_changes(device):
    execute = device._execute

    async def external(command):
        data = await execute(command)
        if command.startswith("ip host"):
            device.records[HOST].append(D)
        return data

    device._execute = external
    result = await m.check(CFG, device, None)
    assert result["status"] == "rollback_failed" and device.records[HOST] == [A, B, D]


@pytest.mark.asyncio
async def test_legacy_and_no_healthy(device):
    device.records[HOST] = [A, B]
    legacy = CFG.copy()
    del legacy["max_active"]
    assert (await m.check(legacy, device, None))["status"] == "protected"
    m.probe.return_value = False
    assert (await m.check(CFG, device, None))["status"] == "no_candidate"
    assert not device.writes


@pytest.mark.asyncio
async def test_bad_member(device):
    device.records[HOST] = [A, B]
    m.probe.side_effect = lambda session, config, ip: ip != B
    assert (await m.check(CFG, device, None))["status"] == "updated"
    assert device.records[HOST] == [A, C]


@pytest.mark.asyncio
async def test_unexpected_dns(device, monkeypatch):
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={D}))
    assert (await m.check(CFG, device, None))["status"] == "rolled_back"
    assert device.records[HOST] == [A]


@pytest.mark.parametrize("limit", [0, 33, -1])
def test_limit(limit):
    with pytest.raises(ValueError):
        m.validate(CFG | {"max_active": limit})


@pytest.mark.asyncio
async def test_rollback_order(device, monkeypatch):
    device.records[HOST] = [A, B]
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={D}))
    assert (await m.check(CFG | {"avoid": A}, device, None))["status"] == "rolled_back"
    assert device.records[HOST] == [A, B]


@pytest.mark.asyncio
async def test_full_set_order_independent(device, monkeypatch):
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={B, A}))
    assert (await m.check(CFG | {"strict_dns": True}, device, None))[
        "status"
    ] == "updated"
    device.records[HOST].reverse()
    assert (await m.check(CFG | {"candidates": B + "," + A}, device, None))[
        "status"
    ] == "healthy"
    assert len(device.saved) == 1


@pytest.mark.asyncio
async def test_reduce(device):
    device.records[HOST] = [A, B]
    assert (await m.check(CFG | {"max_active": 1}, device, None))["status"] == "updated"
    assert device.records[HOST] == [A]


@pytest.mark.asyncio
async def test_empty_discovery(device, monkeypatch):
    device.records[HOST] = [A, B]
    monkeypatch.setattr(m, "discover", AsyncMock(return_value=[]))
    assert (
        await m.check(
            CFG | {"follow": True, "discover": True, "candidates": ""}, device, None
        )
    )["status"] == "healthy"
    assert not device.writes
