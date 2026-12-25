"""Exercise the integration with HA Core, never a real router."""

from types import MappingProxyType
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant

from custom_components import netcraze_dns as integration
from custom_components.netcraze_dns.button import DNSButtonEntity
from custom_components.netcraze_dns.config_flow import NetcrazeFlow
from custom_components.netcraze_dns.sensor import DNSSensorEntity


@pytest.mark.asyncio
async def test_flow_defaults():
    form = await NetcrazeFlow().async_step_user()
    data = form["data_schema"](
        {
            "router": "192.168.0.1",
            "username": "fixture",
            "password": "test",
            "hostname": "example.org",
        }
    )
    assert (
        data["ip_source"] == "manual"
        and "apply" not in data
        and data["interval"] == 30
        and data["tls"]
    )


@pytest.mark.asyncio
async def test_coordinator_and_entities(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    entry = config_entries.ConfigEntry(
        data={"router": "192.168.0.1", "apply": False, "interval": 30},
        discovery_keys=MappingProxyType({}),
        domain=integration.DOMAIN,
        version=1,
        minor_version=1,
        state=config_entries.ConfigEntryState.SETUP_IN_PROGRESS,
        options={},
        source="user",
        subentries_data=None,
        title="example.org",
        unique_id="test",
    )
    run = AsyncMock(return_value={"status": "proposed", "candidate_ip": "1.1.1.1"})
    monkeypatch.setattr(integration, "run", run)
    with patch.object(
        config_entries.ConfigEntries,
        "async_forward_entry_setups",
        new_callable=AsyncMock,
    ):
        assert await integration.async_setup_entry(hass, entry)
    sensor = DNSSensorEntity(entry)
    assert sensor.native_value == "proposed"
    assert sensor.extra_state_attributes["automatic"] is False
    button = DNSButtonEntity(entry)
    await button.async_press()
    assert run.await_count == 2
    await entry.runtime_data.async_shutdown()
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_add_another_domain(tmp_path, monkeypatch):
    from types import SimpleNamespace

    from custom_components.netcraze_dns.router import Router

    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    flow = NetcrazeFlow()
    flow.hass = hass
    entry = SimpleNamespace(
        entry_id="example",
        title="example.org",
        disabled_by=None,
        data=dict(
            router="192.168.0.1",
            tls=False,
            username="fixture",
            password="fixture-secret",
            apply=True,
            candidates="1.1.1.1",
        ),
    )
    monkeypatch.setattr(flow, "_async_current_entries", lambda: [entry])
    monkeypatch.setattr(flow, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(flow, "_abort_if_unique_id_configured", lambda: None)
    monkeypatch.setattr(Router, "login", AsyncMock())
    monkeypatch.setattr(Router, "current", AsyncMock(return_value=()))
    assert (await flow.async_step_user())["step_id"] == "connection"
    form = await flow.async_step_connection({"connection": "example"})
    assert "fixture-secret" not in str(form)
    data = form["data_schema"](
        dict(hostname="VIDEO.example.org.", max_active=2, candidates="8.8.8.8,9.9.9.9")
    )
    assert "apply" not in data and "password" not in data
    from custom_components.netcraze_dns import monitor

    monkeypatch.setattr(monitor, "probe", AsyncMock(return_value=monitor.Probe()))
    monkeypatch.setattr(monitor, "router_dns", AsyncMock(return_value=set()))
    preview = await flow.async_step_domain(data)
    assert preview["step_id"] == "preview"
    result = await flow.async_step_preview({"decision": "monitor"})
    assert result["data"]["password"] == "fixture-secret"
    assert result["title"] == "video.example.org"
    assert result["data"]["candidates"] == data["candidates"]
    flow.async_set_unique_id.assert_awaited_once_with("192.168.0.1_video.example.org")
    await hass.async_stop(force=True)


def make_entry(ip, hostname):
    return config_entries.ConfigEntry(
        data=dict(
            router=ip,
            tls=False,
            username="user",
            password="secret",
            hostname=hostname,
            scheme="https",
            path="/",
            apply=True,
            interval=30,
            max_active=2,
            candidates="8.8.8.8",
            discover=False,
        ),
        discovery_keys=MappingProxyType({}),
        domain=integration.DOMAIN,
        version=1,
        minor_version=1,
        state=config_entries.ConfigEntryState.SETUP_IN_PROGRESS,
        options={},
        source="user",
        subentries_data=None,
        title=hostname,
        unique_id=f"{ip}_{hostname}",
    )


@pytest.mark.asyncio
async def test_router_pause_restart_and_repair(tmp_path, monkeypatch):
    from homeassistant.helpers import issue_registry as ir

    from custom_components.netcraze_dns import monitor as m
    from custom_components.netcraze_dns.router import Router

    ip = "192.168.0.1"
    affected = "media.example.org"
    other = "other.example.org"
    old = ("1.1.1.1",)
    new = ("1.1.1.1", "8.8.8.8")
    records = {}
    writes = []
    saved = []

    async def current(router):
        return records.get((router.base, router.host), old)

    async def replace(router, expected, target):
        writes.append(router.base)
        if router.host == affected:
            records[router.base, router.host] = (*target, "9.9.9.9")
            raise TimeoutError
        router.recoverable = (target,)
        records[router.base, router.host] = target
        return target

    async def save(router):
        saved.append(router.base)

    monkeypatch.setattr(Router, "login", AsyncMock())
    monkeypatch.setattr(Router, "current", current)
    monkeypatch.setattr(Router, "replace", replace)
    monkeypatch.setattr(Router, "save", save)
    monkeypatch.setattr(m, "probe", AsyncMock(return_value=m.Probe()))
    monkeypatch.setattr(m, "router_dns", AsyncMock(return_value=set(new)))
    monkeypatch.setattr(
        config_entries.ConfigEntries, "async_forward_entry_setups", AsyncMock()
    )

    async def setup(hass, entry):
        assert await integration.async_setup_entry(hass, entry)
        return entry.runtime_data.data

    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    first = make_entry(ip, affected)
    result = await setup(hass, first)
    assert result["status"] == "rollback_failed"
    assert result["writes_paused"]
    await first.runtime_data.async_shutdown()
    await hass.async_stop(force=True)

    # A different domain starts first on the next HA boot.
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    sibling = make_entry(ip, other)
    result = await setup(hass, sibling)
    assert result["writes_paused"] and result["candidate_ips"] == list(new)
    assert writes == ["http://" + ip] and not saved
    independent = make_entry("192.168.0.2", other)
    assert (await setup(hass, independent))["status"] == "updated"
    assert saved == ["http://192.168.0.2"]

    from custom_components.netcraze_dns import repairs

    issues = ir.async_get(hass)
    issue = issues.async_get_issue(integration.DOMAIN, "paused_" + ip)
    assert issue.is_fixable and "secret" not in str(issue.data)
    monkeypatch.setattr(
        config_entries.ConfigEntries,
        "async_entries",
        lambda *args, **kwargs: [sibling, independent],
    )
    flow = await repairs.async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass = hass
    form = await flow.async_step_init()
    assert "9.9.9.9" in form["description_placeholders"]["current"]
    records["http://" + ip, affected] = old
    result = await flow.async_step_confirm({})
    assert result["errors"]["base"] == "changed"
    assert (await sibling.runtime_data.update_method())["writes_paused"]
    with patch.object(Router, "current", AsyncMock(side_effect=TimeoutError)):
        result = await flow.async_step_confirm({})
        assert result["errors"]["base"] == "cannot_connect"
    assert (await sibling.runtime_data.update_method())["writes_paused"]
    assert (await flow.async_step_confirm({}))["type"] == "create_entry"
    assert saved == ["http://192.168.0.2"]
    assert (await sibling.runtime_data.update_method())["status"] == "updated"
    assert saved == ["http://192.168.0.2", "http://" + ip]
    await independent.runtime_data.async_shutdown()
    await sibling.runtime_data.async_shutdown()
    await hass.async_stop(force=True)
