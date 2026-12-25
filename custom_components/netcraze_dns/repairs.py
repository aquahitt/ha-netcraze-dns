"""Resume writes only after the user has reviewed a fresh router snapshot."""

import voluptuous as vol
from homeassistant.components.repairs import RepairsFlow
from homeassistant.exceptions import HomeAssistantError

from . import DOMAIN, router_guard
from .monitor import NETWORK_ERRORS
from .router import Router, RouterError, router_session


class ResumeWrites(RepairsFlow):
    def __init__(self, ip, at):
        self.ip = ip
        self.at = at
        self.snapshot = None

    async def _read(self, host):
        # The entry that started the operation can have been removed since.
        entries = [
            entry
            for entry in self.hass.config_entries.async_entries(DOMAIN)
            if not entry.disabled_by and entry.data["router"] == self.ip
        ]
        if not entries:
            raise RouterError
        entry = next((e for e in entries if e.data["hostname"] == host), entries[0])
        config = {**entry.data, "hostname": host}
        async with router_session() as session:
            router = Router(session, config)
            await router.login(config["username"], config["password"])
            return await router.current()

    async def async_step_init(self, user_input=None):
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        guard = router_guard(self.hass, self.ip)
        errors = {}
        async with guard.lock:
            try:
                await guard.load()
            except (HomeAssistantError, OSError):
                return self.async_abort(reason="journal_error")
            pending = guard.pending
            if not pending or pending["at"] != self.at:
                return self.async_abort(reason="stale")
            try:
                current = await self._read(pending["host"])
            except (RouterError, *NETWORK_ERRORS):
                errors["base"] = "cannot_connect"
            else:
                if user_input is not None:
                    if current == self.snapshot:
                        try:
                            await guard.finish()
                        except (HomeAssistantError, OSError):
                            return self.async_abort(reason="journal_error")
                        return self.async_create_entry(data={})
                    errors["base"] = "changed"
                self.snapshot = current
        return self.async_show_form(
            step_id="confirm",
            data_schema=vol.Schema({}),
            description_placeholders={
                "router": self.ip,
                "host": pending["host"],
                "at": pending["at"],
                "old": ", ".join(pending["old"]) or "—",
                "current": ", ".join(self.snapshot) if self.snapshot else "—",
            },
            errors=errors,
        )


async def async_create_fix_flow(hass, issue_id, data):
    return ResumeWrites(data["router"], data["at"])
