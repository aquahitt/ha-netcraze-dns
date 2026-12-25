"""Netcraze DNS Monitor."""

import logging
from datetime import timedelta
from pathlib import Path

from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .guard import WriteGuard
from .monitor import NETWORK_ERRORS, run
from .router import LoginError, RouterError, router_address

DOMAIN = "netcraze_dns"
PLATFORMS = [Platform.SENSOR, Platform.BUTTON]
_LOGGER = logging.getLogger(__name__)


def router_guard(hass, ip):
    ip = router_address(ip)
    guards = hass.data.setdefault(DOMAIN, {})
    if ip not in guards:
        guards[ip] = WriteGuard(Path(hass.config.path(".storage", DOMAIN, ip)))
    return guards[ip]


def report_pending(hass, ip, pending):
    ir.async_create_issue(
        hass,
        DOMAIN,
        f"paused_{ip}",
        is_fixable=True,
        severity=ir.IssueSeverity.ERROR,
        translation_key="writes_paused",
        data={"router": ip, "at": pending["at"]},
        translation_placeholders={
            "router": ip,
            "host": pending["host"],
            "at": pending["at"],
            "old": ", ".join(pending["old"]) or "—",
        },
    )


async def async_setup_entry(hass, entry):
    settings = {**entry.data, **entry.options}
    ip = settings["router"]
    guard = router_guard(hass, ip)

    async def update():
        async with guard.lock:
            storage_error = False
            try:
                await guard.load()
                result = await run(settings, guard)
            except LoginError:
                result = {"status": "invalid_auth"}
            except HomeAssistantError:
                _LOGGER.exception("Cannot access DNS write journal for %s", ip)
                storage_error = True
                result = {"status": "check_failed"}
            except (RouterError, *NETWORK_ERRORS):
                result = {"status": "check_failed"}
            finally:
                if guard.pending is not None:
                    report_pending(hass, ip, guard.pending)
            return {
                **result,
                "checked_at": dt_util.utcnow().isoformat(),
                "automatic": settings["apply"],
                "writes_paused": storage_error or guard.pending is not None,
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
