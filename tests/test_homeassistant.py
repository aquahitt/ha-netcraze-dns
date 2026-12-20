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
