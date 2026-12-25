"""One configuration entry per router and hostname."""

from time import monotonic

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.helpers import selector

from . import DOMAIN
from .monitor import NETWORK_ERRORS, validate
from .router import LoginError, Router, RouterError, name, router_session
from .summary import details, dns_text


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
        vol.Required("max_active", default=values.get("max_active", 1)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=32)
        ),
        vol.Required("strict_dns", default=values.get("strict_dns", False)): bool,
        vol.Required("interval", default=values.get("interval", 30)): vol.All(
            vol.Coerce(int), vol.Range(min=5, max=1440)
        ),
        vol.Required("discover", default=values.get("discover", True)): bool,
        vol.Required("follow", default=values.get("follow", False)): bool,
        vol.Required("apply", default=values.get("apply", False)): bool,
        vol.Required("notify", default=values.get("notify", False)): bool,
        vol.Required("notify_after", default=values.get("notify_after", 2)): vol.All(
            vol.Coerce(int), vol.Range(min=1, max=10)
        ),
    }


class NetcrazeFlow(config_entries.ConfigFlow, domain=DOMAIN):
    VERSION = 1

    @staticmethod
    @callback
    def async_get_options_flow(config_entry):
        return DNSOptions()

    async def async_step_user(self, user_input=None):
        if user_input is None and getattr(self, "hass", None) is not None:
            self.connections = {
                entry.entry_id: entry
                for entry in self._async_current_entries()
                if "router" in entry.data and not entry.disabled_by
            }
            if self.connections:
                return await self.async_step_connection()
        return await self.async_step_domain(user_input)

    async def async_step_connection(self, user_input=None):
        if user_input is not None:
            self.source_entry = self.connections.get(user_input["connection"])
            return await self.async_step_domain()
        choices = {
            key: f"{entry.data['router']} · {entry.title}"
            for key, entry in self.connections.items()
        }
        return self.async_show_form(
            step_id="connection",
            data_schema=vol.Schema(
                {
                    vol.Required("connection", default="new"): vol.In(
                        {"new": "＋", **choices}
                    )
                }
            ),
        )

    async def async_step_domain(self, user_input=None):
        source = getattr(self, "source_entry", None)
        errors = {}
        if user_input is not None:
            data = dict(user_input)
            if source:
                data.update(
                    {
                        k: source.data[k]
                        for k in ("router", "tls", "username", "password")
                    }
                )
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
        connection = (
            {}
            if source
            else {
                vol.Required("router"): str,
                vol.Required("tls", default=True): bool,
                vol.Required("username"): str,
                vol.Required("password"): selector.TextSelector(
                    selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
                ),
            }
        )
        schema = vol.Schema(
            {
                **connection,
                vol.Required("hostname"): str,
                **fields(user_input or {}),
            }
        )
        return self.async_show_form(
            step_id="domain",
            data_schema=self.add_suggested_values_to_schema(
                schema, {k: v for k, v in (user_input or {}).items() if k != "password"}
            ),
            errors=errors,
        )


def _comparison(data):
    old = data.get("current_ips") or []
    new = data.get("candidate_ips") or []
    return {
        "current": ", ".join(old) or "—",
        "target": ", ".join(new) or "—",
        "keep": ", ".join(ip for ip in old if ip in new) or "—",
        "remove": ", ".join(ip for ip in old if ip not in new) or "—",
        "add": ", ".join(ip for ip in new if ip not in old) or "—",
    }


def _evidence(data):
    return tuple(
        data.get(key)
        for key in (
            "current_ips",
            "candidate_ips",
            "_excluded",
            "dns_status",
            "dns_ips",
            "discovery_incomplete",
            "reason",
            "stage",
            "http_status",
        )
    )


class DNSOptions(config_entries.OptionsFlow):
    _offer = None

    def _current(self, coordinator):
        entry = self.hass.config_entries.async_get_entry(self.handler)
        return (
            entry is not None
            and entry.state is config_entries.ConfigEntryState.LOADED
            and not entry.disabled_by
            and getattr(entry, "runtime_data", None) is coordinator
            and coordinator.settings == {**entry.data, **entry.options}
        )

    async def async_step_init(self, user_input=None):
        self._offer = None
        entry = self.config_entry
        choices = []
        if entry.state is config_entries.ConfigEntryState.LOADED:
            choices.append("inspect")
            if not entry.options.get("apply", entry.data["apply"]):
                choices.append("apply_once")
        choices.append("settings")
        return self.async_show_menu(step_id="init", menu_options=choices)

    def _info(self, data):
        ru = self.hass.config.language.startswith("ru")
        return dict(
            dns=dns_text(data, ru),
            explanation=data["explanation"],
            action=data["next_action"],
            checks=details(data, ru),
        )

    def _result(self, data, changed=False):
        ru = self.hass.config.language.startswith("ru")
        notice = ""
        if changed:
            notice = (
                "Предложение изменилось или истекло. Ничего не записано. Откройте предложение заново."
                if ru
                else "Offer changed or expired. Nothing written. Open a new offer."
            )
        addresses = _comparison(data)
        self._result_info = {
            **self._info(data),
            "notice": notice,
            "status": data["status"],
            "current": addresses["current"],
            "target": addresses["target"] if data["status"] == "proposed" else "—",
            "limit": str(data.get("max_active", "—")),
            "count": str(
                data.get("pinned_count")
                if data.get("pinned_count") is not None
                else "—"
            ),
        }
        return self.async_show_form(
            step_id="result",
            data_schema=vol.Schema({}),
            description_placeholders=self._result_info,
        )

    async def async_step_result(self, user_input=None):
        return self.async_create_entry(title="", data=self.config_entry.options)

    async def async_step_inspect(self, user_input=None):
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None or not self._current(coordinator):
            return self.async_abort(reason="stale")
        return self._result(await coordinator.manual())

    async def async_step_apply_once(self, user_input=None):
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if (
            coordinator is None
            or not self._current(coordinator)
            or coordinator.settings["apply"]
        ):
            return self.async_abort(reason="stale")
        data = await coordinator.manual()
        if (
            data["status"] != "proposed"
            or data["writes_paused"]
            or data["dns_status"] == "error"
        ):
            return self._result(data)
        self._offer = (coordinator, _evidence(data), monotonic() + 300)
        self._confirm_info = {
            **self._info(data),
            **_comparison(data),
            "router": coordinator.settings["router"],
            "host": coordinator.settings["hostname"],
        }
        return await self.async_step_confirm()

    async def async_step_confirm(self, user_input=None):
        if self._offer is None:
            return self.async_abort(reason="stale")
        if not user_input or user_input.get("confirm") is not True:
            return self.async_show_form(
                step_id="confirm",
                data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
                description_placeholders=self._confirm_info,
                errors={"base": "confirm_required"} if user_input is not None else {},
            )

        coordinator, evidence, deadline = self._offer
        self._offer = None
        if not self._current(coordinator):
            return self.async_abort(reason="stale")

        def approve(plan):
            return (
                monotonic() < deadline
                and self._current(coordinator)
                and _evidence(plan) == evidence
            )

        result = await coordinator.manual(approve)
        return self._result(
            result,
            changed=result["status"] == "proposed" and not result["writes_paused"],
        )

    async def async_step_settings(self, user_input=None):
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
            step_id="settings",
            data_schema=vol.Schema(fields(user_input or current)),
            errors=errors,
        )
