"""One configuration entry per router and hostname."""

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from . import DOMAIN
from .monitor import NETWORK_ERRORS, validate
from .router import LoginError, Router, RouterError, name, router_session


def fields(values):
    return {
        vol.Required("scheme", default=values.get("scheme", "https")): vol.In(
            ["https", "http"]
        ),
        vol.Required("port", default=values.get("port", 0)): vol.All(
            vol.Coerce(int), vol.Range(min=0, max=65535)
        ),
        vol.Required("path", default=values.get("path", "/")): str,
        **{
            vol.Optional(k, default=values.get(k, "")): str
            for k in ("marker", "asset", "candidates", "avoid")
        },
        vol.Required("interval", default=values.get("interval", 30)): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1440)
        ),
        vol.Required("discover", default=values.get("discover", True)): bool,
        vol.Required("follow", default=values.get("follow", False)): bool,
        vol.Required("apply", default=values.get("apply", False)): bool,
    }


class NetcrazeFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return DNSOptions()

    async def async_step_user(self, user_input=None):
        errors = {}
        if user_input is not None:
            data = dict(user_input)
            try:
                data["hostname"] = name(data["hostname"])
                validate(data)
                await self.async_set_unique_id(f"{data['router']}_{data['hostname']}")
                self._abort_if_unique_id_configured()
                async with router_session() as session:
                    router = Router(session, data)
                    await router.login(data["username"], data["password"])
                    await router.current()
            except LoginError:
                errors["base"] = "invalid_auth"
            except ValueError:
                errors["base"] = "invalid_input"
            except (RouterError, *NETWORK_ERRORS):
                errors["base"] = "cannot_connect"
            else:
                return self.async_create_entry(title=data["hostname"], data=data)
        schema = vol.Schema(
            {
                vol.Required("router"): str,
                vol.Required("tls", default=True): bool,
                vol.Required("username"): str,
                vol.Required("password"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
                vol.Required("hostname"): str,
                **fields(user_input or {}),
            }
        )
        return self.async_show_form(
            step_id="user",
            data_schema=self.add_suggested_values_to_schema(
                schema, {k: v for k, v in (user_input or {}).items() if k != "password"}
            ),
            errors=errors,
        )


class DNSOptions(config_entries.OptionsFlow):
    async def async_step_init(self, user_input=None):
        current = {**self.config_entry.data, **self.config_entry.options}
        errors = {}
        if user_input is not None:
            try:
                validate({**current, **user_input})
            except ValueError:
                errors["base"] = "invalid_input"
            else:
                return self.async_create_entry(title="", data=user_input)
        return self.async_show_form(
            step_id="init",
            data_schema=vol.Schema(fields(user_input or current)),
            errors=errors,
        )
