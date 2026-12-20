"""Netcraze DNS Monitor."""

import asyncio
import logging
from datetime import timedelta

from homeassistant.const import Platform
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .monitor import NETWORK_ERRORS, run
from .router import LoginError, RouterError

DOMAIN = "netcraze_dns"
PLATFORMS = [Platform.SENSOR, Platform.BUTTON]
_LOGGER = logging.getLogger(__name__)


async def async_setup_entry(hass, entry):
    settings = {**entry.data, **entry.options}
    lock = hass.data.setdefault(DOMAIN, {}).setdefault(
        settings["router"], asyncio.Lock()
    )

    async def update():
        async with lock:
            try:
                result = await run(settings)
            except LoginError:
                result = {"status": "invalid_auth"}
            except (RouterError, *NETWORK_ERRORS):
                result = {"status": "check_failed"}
            return {
                **result,
                "checked_at": dt_util.utcnow().isoformat(),
                "automatic": settings["apply"],
            }

    entry.runtime_data = DataUpdateCoordinator(
        hass,
        _LOGGER,
        name=entry.title,
        config_entry=entry,
        update_interval=timedelta(minutes=settings["interval"]),
        update_method=update,
    )
    await entry.runtime_data.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def _reload(hass, entry):
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
