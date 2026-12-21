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
    assert data["apply"] is False and data["interval"] == 30 and data["tls"]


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
    assert not data["apply"] and "password" not in data
    result = await flow.async_step_domain(data)
    assert result["data"]["password"] == "fixture-secret"
    assert result["title"] == "video.example.org"
    assert result["data"]["candidates"] == data["candidates"]
    flow.async_set_unique_id.assert_awaited_once_with("192.168.0.1_video.example.org")
    await hass.async_stop(force=True)
