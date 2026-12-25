import asyncio
from unittest.mock import AsyncMock, MagicMock

import pytest
from homeassistant.exceptions import HomeAssistantError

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
    monkeypatch.setattr(m, "probe", AsyncMock(return_value=m.Probe()))
    return r


@pytest.mark.asyncio
async def test_hopper_and_domains(device, guard):
    preview = await m.check(CFG | {"apply": False}, device, None, guard)
    assert preview["candidate_ips"] == [A, B] and not device.writes
    result = await m.check(CFG, device, None, guard)
    assert result["status"] == "updated" and result["dns_ips"] == [B]
    assert device.records[HOST] == [A, B] and device.saved == [[A, B]]
    assert (await m.check(CFG, device, None, guard))["status"] == "healthy"
    assert device.writes == [f"ip host {HOST} {B}"]
    device.host = "other.example.org"
    await m.check(CFG | {"hostname": device.host, "candidates": C}, device, None, guard)
    assert device.records == {HOST: [A, B], device.host: [D, C]}


@pytest.mark.asyncio
async def test_follow_and_filter(device, guard, monkeypatch):
    device.records[HOST] = [A, B]
    monkeypatch.setattr(
        m, "discover", AsyncMock(return_value=m.Discovery([B, C, D], True))
    )
    result = await m.check(
        CFG | {"discover": True, "candidates": "", "follow": True, "avoid": D},
        device,
        None,
        guard,
    )
    assert result["status"] == "updated" and device.records[HOST] == [B, C]
    assert device.writes == [f"ip host {HOST} {C}", f"no ip host {HOST} {A}"]


@pytest.mark.asyncio
async def test_strict_rollback(device, guard):
    result = await m.check(CFG | {"strict_dns": True}, device, None, guard)
    assert result["status"] == "rolled_back" and device.records[HOST] == [A]
    assert not device.saved


@pytest.mark.asyncio
async def test_partial_write(device, guard):
    execute = device._execute

    async def failure(command):
        data = await execute(command)
        if command == f"ip host {HOST} {C}":
            raise TimeoutError
        return data

    device._execute = failure
    result = await m.check(CFG | {"max_active": 3}, device, None, guard)
    assert result["status"] == "rolled_back" and device.records[HOST] == [A]
    assert not device.saved


@pytest.mark.asyncio
async def test_unknown_changes(device, guard):
    execute = device._execute

    async def external(command):
        data = await execute(command)
        if command.startswith("ip host"):
            device.records[HOST].append(D)
        return data

    device._execute = external
    result = await m.check(CFG, device, None, guard)
    assert result["status"] == "rollback_failed" and device.records[HOST] == [A, B, D]


@pytest.mark.asyncio
async def test_legacy_and_no_healthy(device, guard):
    device.records[HOST] = [A, B]
    legacy = CFG.copy()
    del legacy["max_active"]
    assert (await m.check(legacy, device, None, guard))["status"] == "protected"
    m.probe.return_value = m.Probe(reason="timeout")
    assert (await m.check(CFG, device, None, guard))["status"] == "no_candidate"
    assert not device.writes


@pytest.mark.asyncio
async def test_bad_member(device, guard):
    device.records[HOST] = [A, B]
    m.probe.side_effect = lambda session, config, ip: (
        m.Probe() if ip != B else m.Probe(reason="timeout")
    )
    assert (await m.check(CFG, device, None, guard))["status"] == "updated"
    assert device.records[HOST] == [A, C]


@pytest.mark.asyncio
async def test_unexpected_dns(device, guard, monkeypatch):
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={D}))
    assert (await m.check(CFG, device, None, guard))["status"] == "rolled_back"
    assert device.records[HOST] == [A]


@pytest.mark.parametrize("limit", [0, 33, -1])
def test_limit(limit):
    with pytest.raises(ValueError):
        m.validate(CFG | {"max_active": limit})


@pytest.mark.asyncio
async def test_rollback_order(device, guard, monkeypatch):
    device.records[HOST] = [A, B]
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={D}))
    assert (await m.check(CFG | {"avoid": A}, device, None, guard))[
        "status"
    ] == "rolled_back"
    assert device.records[HOST] == [A, B]


@pytest.mark.asyncio
async def test_full_set_order_independent(device, guard, monkeypatch):
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={B, A}))
    assert (await m.check(CFG | {"strict_dns": True}, device, None, guard))[
        "status"
    ] == "updated"
    device.records[HOST].reverse()
    assert (await m.check(CFG | {"candidates": B + "," + A}, device, None, guard))[
        "status"
    ] == "healthy"
    assert len(device.saved) == 1


@pytest.mark.asyncio
async def test_reduce(device, guard):
    device.records[HOST] = [A, B]
    assert (await m.check(CFG | {"max_active": 1}, device, None, guard))[
        "status"
    ] == "updated"
    assert device.records[HOST] == [A]


@pytest.mark.asyncio
async def test_empty_discovery(device, guard, monkeypatch):
    device.records[HOST] = [A, B]
    monkeypatch.setattr(m, "discover", AsyncMock(return_value=m.Discovery([], False)))
    assert (
        await m.check(
            CFG | {"follow": True, "discover": True, "candidates": ""},
            device,
            None,
            guard,
        )
    )["status"] == "healthy"
    assert not device.writes


class PublicDNS:
    """The first resolver returns B and C, the second varies per test."""

    def __init__(self, second):
        self.second = second

    def get(self, url, **kwargs):
        reply = self.second if url == m.DOH[1] else answer(B, C)
        if isinstance(reply, Exception):
            raise reply
        context = MagicMock()
        response = context.__aenter__.return_value
        response.status = 200
        response.json = AsyncMock(return_value=reply)
        return context


def answer(*ips):
    return {"Status": 0, "Answer": [{"type": 1, "data": ip} for ip in ips]}


FOLLOW = CFG | {"follow": True, "discover": True, "candidates": ""}


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        TimeoutError(),
        {"Status": 2},
        answer(),
        answer("192.168.1.5"),
        answer(B, "invalid"),
        answer(B, 123456789),
        {"Status": 0, "Answer": [{"type": "1", "data": A}, {"type": 1, "data": B}]},
        answer(B) | {"TC": True},
        answer(*(f"4.4.4.{n}" for n in range(1, 18))),
    ],
)
async def test_incomplete_discovery_preserves_working_ips(device, guard, reply):
    device.records[HOST] = [A, B]
    result = await m.check(FOLLOW, device, PublicDNS(reply), guard)
    assert not device.writes and not device.saved
    assert result["status"] == "healthy" and result["discovery_incomplete"]


@pytest.mark.asyncio
async def test_failed_resolvers_and_manual_list(device, guard, monkeypatch):
    monkeypatch.setattr(m, "DOH", (m.DOH[1], m.DOH[1]))
    device.records[HOST] = [A, B]
    await m.check(FOLLOW | {"candidates": C}, device, PublicDNS(TimeoutError()), guard)
    assert not device.writes


@pytest.mark.asyncio
async def test_partial_still_replaces_failed_ip(device, guard):
    device.records[HOST] = [A, B]
    m.probe.side_effect = lambda web, config, ip: (
        m.Probe() if ip != B else m.Probe(reason="timeout")
    )
    await m.check(FOLLOW, device, PublicDNS(TimeoutError()), guard)
    assert device.saved == [[A, C]]


@pytest.mark.asyncio
async def test_complete_discovery_can_remove_healthy_ip(device, guard):
    device.records[HOST] = [A, B]
    await m.check(FOLLOW, device, PublicDNS(answer(C)), guard)
    assert device.saved == [[B, C]]


@pytest.mark.asyncio
async def test_strict_does_not_loop(device, guard):
    strict = CFG | {"strict_dns": True}
    results = [await m.check(strict, device, None, guard) for _ in range(3)]
    assert len(device.writes) == 2 and not device.saved
    assert [r["status"] for r in results] == [
        "rolled_back",
        "dns_mismatch",
        "dns_mismatch",
    ]
    assert results[-1]["strict_retry_paused"]
    assert (await m.check(CFG, device, None, guard))["status"] == "updated"


@pytest.mark.asyncio
async def test_failed_rollback_blocks_sibling(device, guard, monkeypatch):
    original = device._execute

    async def changed(command):
        result = await original(command)
        if command == f"ip host {HOST} {B}":
            device.records[HOST].append(C)
        return result

    monkeypatch.setattr(device, "_execute", changed)
    result = await m.check(CFG, device, None, guard)
    assert result["status"] == "rollback_failed"
    device.host = "other.example.org"
    sibling = await m.check(CFG | {"hostname": device.host}, device, None, guard)
    assert not device.saved and device.records[device.host] == [D]
    assert sibling["candidate_ips"] == [D, A]


@pytest.mark.asyncio
async def test_strict_pause_survives_restart_and_can_retry(device, guard, monkeypatch):
    strict = CFG | {"strict_dns": True}
    await m.check(strict, device, None, guard)
    restarted = type(guard)(guard.path)
    await restarted.load()
    await m.check(strict, device, None, restarted)
    assert len(device.writes) == 2
    await m.check(strict | {"apply": False}, device, None, restarted)
    assert len(device.writes) == 2
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={A, B}))
    assert (await m.check(strict, device, None, restarted))["status"] == "updated"


@pytest.mark.asyncio
async def test_strict_retry_on_new_target(device, guard, monkeypatch):
    strict = CFG | {"strict_dns": True}
    await m.check(strict, device, None, guard)
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value={A, C}))
    result = await m.check(strict | {"candidates": C}, device, None, guard)
    assert result["status"] == "updated"


@pytest.mark.asyncio
async def test_strict_timeout_does_not_disable_retry(device, guard, monkeypatch):
    strict = CFG | {"strict_dns": True}
    monkeypatch.setattr(
        m, "router_dns", AsyncMock(side_effect=[TimeoutError(), {A, B}])
    )
    assert (await m.check(strict, device, None, guard))["status"] == "rolled_back"
    assert (await m.check(strict, device, None, guard))["status"] == "updated"


@pytest.mark.asyncio
async def test_journal_before_first_command(device, guard, monkeypatch):
    original = device._execute
    observed = []

    async def capture(command):
        if command.startswith("ip host "):
            restarted = type(guard)(guard.path)
            await restarted.load()
            observed.append(restarted.pending)
        return await original(command)

    monkeypatch.setattr(device, "_execute", capture)
    await m.check(CFG | {"password": "unused-secret"}, device, None, guard)
    assert observed[0]["host"] == HOST and observed[0]["old"] == [A]
    assert "unused-secret" not in str(observed)
    restarted = type(guard)(guard.path)
    await restarted.load()
    assert restarted.pending is None


@pytest.mark.asyncio
async def test_journal_write_error_prevents_change(device, guard, monkeypatch):
    from custom_components.netcraze_dns import guard as journal

    monkeypatch.setattr(journal, "save_json", MagicMock(side_effect=OSError()))
    with pytest.raises(HomeAssistantError):
        await m.check(CFG, device, None, guard)
    assert not device.saved and not device.writes


@pytest.mark.asyncio
async def test_interrupted_rollback_leaves_journal(device, guard, monkeypatch):
    original = device._execute

    async def interrupt(command):
        if command.startswith("no ip host"):
            raise asyncio.CancelledError
        return await original(command)

    monkeypatch.setattr(device, "_execute", interrupt)
    with pytest.raises(asyncio.CancelledError):
        await m.check(CFG | {"strict_dns": True}, device, None, guard)
    restarted = type(guard)(guard.path)
    await restarted.load()
    assert restarted.pending["host"] == HOST
    device.host = "other.example.org"
    await m.check(CFG | {"hostname": device.host}, device, None, restarted)
    assert len(device.writes) == 1 and not device.saved


@pytest.mark.asyncio
@pytest.mark.parametrize("content", ["{}", '{"pending": {}, "strict": {}}', "null"])
async def test_damaged_journal_fails_closed(guard, content):
    guard.path.write_text(content)
    with pytest.raises(HomeAssistantError):
        await guard.load()


@pytest.mark.asyncio
async def test_partial_discovery_does_not_override_exclusions(device, guard):
    device.records[HOST] = [A, B]
    await m.check(FOLLOW | {"avoid": A}, device, PublicDNS(TimeoutError()), guard)
    assert device.saved == [[B, C]]


@pytest.mark.asyncio
async def test_manual_follow_without_public_dns(device, guard):
    await m.check(CFG | {"follow": True, "candidates": B}, device, None, guard)
    assert device.saved == [[B]]


@pytest.mark.asyncio
async def test_explicit_read_only_does_not_touch_router_or_guard(device, guard):
    await m.check(CFG | {"strict_dns": True}, device, None, guard)
    before = guard.path.read_bytes()
    result = await m.check(CFG, device, None, guard, preview=True)
    assert result["status"] == "proposed" and result["dns_ips"] == [A]
    assert guard.path.read_bytes() == before and len(device.writes) == 2
    assert not device.saved


@pytest.mark.asyncio
async def test_apply_once_uses_normal_transaction(device, guard):
    c = CFG | {"apply": False}
    observed = []

    def approve(plan):
        observed.append(plan["candidate_ips"])
        return True

    result = await m.check(c, device, None, guard, approve=approve)
    assert observed and result["status"] == "updated"
    assert device.saved == [[A, B]] and result["dns_ips"] == [B]
    assert not c["apply"] and guard.pending is None


@pytest.mark.asyncio
async def test_apply_once_still_rolls_back(device, guard):
    result = await m.check(
        CFG | {"apply": False, "strict_dns": True},
        device,
        None,
        guard,
        approve=lambda _: True,
    )
    assert result["status"] == "rolled_back" and result["reason"] == "dns_mismatch"
    assert device.records[HOST] == [A] and not device.saved and guard.pending is None


@pytest.mark.asyncio
async def test_apply_once_never_bypasses_pending(device, guard):
    await guard.begin("other.example.org", [D], [D, B])
    result = await m.check(
        CFG | {"apply": False}, device, None, guard, approve=lambda _: True
    )
    assert result["status"] == "proposed" and not device.writes
    assert guard.pending["host"] == "other.example.org"


@pytest.mark.asyncio
async def test_approval_changed_while_journaling(device, guard):
    votes = iter([True, False])
    result = await m.check(
        CFG | {"apply": False}, device, None, guard, approve=lambda _: next(votes)
    )
    assert (
        result["status"] == "proposed" and not device.writes and guard.pending is None
    )


@pytest.mark.asyncio
async def test_one_shot_rolls_back_if_written_order_changes(guard, device, monkeypatch):
    original = device._execute

    async def reversed_order(command):
        value = await original(command)
        if command.startswith("ip host"):
            device.records[HOST].reverse()
        return value

    monkeypatch.setattr(device, "_execute", reversed_order)
    result = await m.check(
        CFG | {"apply": False}, device, None, guard, approve=lambda _: True
    )
    assert result["status"] == "rolled_back" and device.records[HOST] == [A]
    assert not device.saved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "scenario,cause",
    [
        ("timeout", "timeout"),
        ("follow", "follow"),
        ("limit", "limit"),
        ("excluded", "excluded"),
        ("new", "add"),
        ("extend", "add"),
        ("skipped", "add"),
    ],
)
async def test_record_exact_trigger(device, guard, monkeypatch, scenario, cause):
    cfg = dict(CFG, max_active=1)
    if scenario == "timeout":
        monkeypatch.setattr(
            m,
            "probe",
            AsyncMock(
                side_effect=[
                    m.Probe(reason="timeout"),
                    m.Probe(reason="timeout"),
                    m.Probe(),
                    m.Probe(),
                ]
            ),
        )
    if scenario == "limit":
        device.records[HOST] = [A, B]
    if scenario == "follow":
        cfg.update(candidates=B, follow=True)
    if scenario == "excluded":
        cfg.update(avoid=A)
    if scenario in ("new", "skipped"):
        device.records[HOST] = []
    if scenario == "skipped":
        cfg.update(avoid=A)
    if scenario == "extend":
        cfg.update(max_active=2)
    old = list(device.records[HOST])
    result = await m.check(cfg, device, None, guard)
    assert result["status"] == "updated" and result["reason"] == "updated"
    op = result["_operation"]
    assert op["old"] == old and op["target"] == device.records[HOST]
    assert op["causes"][0]["reason"] == cause and op["mode"] == "auto"
    assert op["outcome"] == "updated" and not op["failure"]


@pytest.mark.asyncio
async def test_mixed_reasons_and_save_failure(device, guard, monkeypatch):
    device.records[HOST] = [A, B, C]

    async def probe(web, c, ip):
        return m.Probe("asset", "http_status", 404) if ip == A else m.Probe()

    monkeypatch.setattr(m, "probe", probe)
    device.save = AsyncMock(side_effect=[TimeoutError, None])
    result = await m.check(dict(CFG, max_active=1, avoid=B), device, None, guard)
    op = result["_operation"]
    assert [x["reason"] for x in op["causes"]] == ["http_status", "excluded"]
    assert op["causes"][0]["http_status"] == 404 and op["causes"][0]["stage"] == "asset"
    assert (
        op["failure"]["reason"] == "save_failed" and result["status"] == "rolled_back"
    )


@pytest.mark.asyncio
async def test_save_failure_records_verified_not_saved(device, guard):
    device.save = AsyncMock(side_effect=[TimeoutError, None])
    data = await m.check(CFG, device, None, guard)
    assert data["_operation"]["verified"] is True
    assert data["_operation"]["outcome"] == "rolled_back"
    assert data["_operation"]["failure"]["reason"] == "save_failed"


@pytest.mark.asyncio
async def test_rollback_repeat_signature_distinguishes_verification_ip(
    device, guard, monkeypatch
):
    async def probe(web, c, ip):
        if len(device.records[HOST]) == 2 and ip == B:
            return m.Probe("page", "timeout")
        return m.Probe()

    monkeypatch.setattr(m, "probe", probe)
    result = await m.check(CFG, device, None, guard)
    op = result["_operation"]
    assert not op["verified"] and op["failure"]["ip"] == B
    assert op["failure"]["reason"] == "timeout" and op["outcome"] == "rolled_back"
