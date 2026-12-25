"""Netcraze DNS Monitor."""

import asyncio
import logging
from datetime import timedelta
from pathlib import Path

from homeassistant.const import Platform
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator
from homeassistant.util import dt as dt_util

from .guard import WriteGuard
from .history import History, operation_message, streak_text
from .monitor import NETWORK_ERRORS, ExclusionError, check_reserve, run
from .notifications import Notifications
from .router import LoginError, RouterError, router_address
from .summary import describe, explanation

DOMAIN = "netcraze_dns"
RESERVE_TIMEOUT = 20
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


class DNSCoordinator(DataUpdateCoordinator):
    """Serialize scheduled checks, read-only inspections and approved writes."""

    def __init__(self, hass, entry):
        self.settings = {**entry.data, **entry.options}
        self.history = History(hass, entry.entry_id)
        self.notices = Notifications(hass, entry.entry_id)
        self.guard = router_guard(hass, self.settings["router"])
        super().__init__(
            hass,
            _LOGGER,
            name=entry.title,
            config_entry=entry,
            update_interval=timedelta(minutes=self.settings["interval"]),
            update_method=self.poll,
        )

    async def poll(self):
        async with self.guard.lock:
            data = await self._evaluate()
            await self.notices.process(data, self.settings)
            return data

    async def manual(self, approve=None):
        async with self.guard.lock:
            result = await self._evaluate(preview=approve is None, approve=approve)
            if approve is not None:
                if result["status"] != "proposed":
                    await self.notices.process(result, self.settings)
                self.async_set_updated_data(result)
            return result

    async def reserve(self):
        """Do not queue optional checks or publish their results to the sensor."""
        if self.guard.lock.locked():
            return {"status": "busy"}
        async with self.guard.lock:
            try:
                async with asyncio.timeout(RESERVE_TIMEOUT):
                    await self.guard.load()
                    if self.guard.pending is not None:
                        return {"status": "paused"}
                    return await check_reserve(self.settings)
            except LoginError:
                self.config_entry.async_start_reauth(self.hass)
                return {"status": "invalid_auth"}
            except ExclusionError:
                return {"status": "exclusion_error"}
            except TimeoutError:
                return {"status": "timeout"}
            except HomeAssistantError:
                return {"status": "journal_error"}
            except (RouterError, *NETWORK_ERRORS):
                return {"status": "router_error"}

    async def _evaluate(self, *, preview=False, approve=None):
        guard = self.guard
        ip = self.settings["router"]
        try:
            await guard.load()
            result = await run(self.settings, guard, preview=preview, approve=approve)
        except LoginError:
            self.config_entry.async_start_reauth(self.hass)
            result = dict(status="invalid_auth", stage="router", reason="invalid_auth")
        except ExclusionError:
            result = dict(
                status="check_failed", stage="policy", reason="exclusion_error"
            )
        except HomeAssistantError:
            _LOGGER.exception("Cannot access DNS write journal for %s", ip)
            result = dict(
                status="check_failed", stage="journal", reason="journal_error"
            )
        except (RouterError, *NETWORK_ERRORS):
            result = dict(status="check_failed", stage="router", reason="router_error")
        finally:
            if guard.pending is not None:
                report_pending(self.hass, ip, guard.pending)
        if guard.pending and guard.pending["host"] == self.settings.get("hostname"):
            result["_interrupted"] = True
        result.setdefault("dns_status", "not_checked")
        result.update(
            checked_at=dt_util.utcnow().isoformat(),
            automatic=self.settings["apply"],
            writes_paused=guard.pending is not None
            or result.get("reason") == "journal_error",
        )
        ru = self.hass.config.language.startswith("ru")
        result.update(
            explanation=explanation(result, ru), next_action=describe(result, ru)
        )
        if not preview and not (approve is not None and result["status"] == "proposed"):
            await self.history.record(result)
            if "_operation" in result:
                result["explanation"] = operation_message(result, ru)
            if result["status"] == "rolled_back" and result["rollback_count"] > 1:
                result["next_action"] = (
                    streak_text(result["rollback_count"], ru)
                    + " "
                    + result["next_action"]
                )
        return result


async def async_setup_entry(hass, entry):
    entry.runtime_data = DNSCoordinator(hass, entry)
    await entry.runtime_data.async_config_entry_first_refresh()
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_reload))
    return True


async def _reload(hass, entry):
    coordinator = entry.runtime_data
    async with coordinator.guard.lock:
        await coordinator.history.reset()
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass, entry):
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)


async def async_remove_entry(hass, entry):
    await History(hass, entry.entry_id).store.async_remove()
    await Notifications(hass, entry.entry_id).store.async_remove()
