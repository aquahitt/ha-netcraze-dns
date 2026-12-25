"""One configuration entry per router and hostname."""

from time import monotonic

import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import selector
from homeassistant.util import dt as dt_util

from . import DOMAIN, router_guard
from .monitor import (
    NETWORK_ERRORS,
    ExclusionError,
    can_apply_once,
    run,
    supports_reserve,
    validate,
)
from .router import LoginError, Router, RouterError, name, router_session
from .summary import describe, details, dns_text, explanation, reserve_hint


class SourceError(ValueError):
    """The selected mode and the list of addresses disagree."""


def _choice(choices, key):
    return selector.SelectSelector(
        selector.SelectSelectorConfig(
            options=choices,
            translation_key=key,
            mode=selector.SelectSelectorMode.DROPDOWN,
        )
    )


def _credentials(username=vol.UNDEFINED):
    return {
        vol.Required("username", default=username): str,
        vol.Required("password"): selector.TextSelector(
            selector.TextSelectorConfig(type=selector.TextSelectorType.PASSWORD)
        ),
    }


def _source(values):
    if "ip_source" in values:
        return values["ip_source"]
    if not values.get("discover"):
        return "manual"
    return "mixed" if values.get("candidates", "").strip() else "public"


def _set_source(values):
    # Preserve the existing storage format for 0.3 and older entries.
    source = values.pop("ip_source")
    if bool(values.get("candidates", "").strip()) != (source != "public"):
        raise SourceError
    values["discover"] = source != "manual"


def fields(values):
    return {
        vol.Required("ip_source", default=_source(values)): _choice(
            ["manual", "public", "mixed"], "ip_source"
        ),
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

    _draft = None
    _can_apply = False
    _preview_info = None

    def _domain_form(self, values, errors=None):
        connection = (
            {}
            if getattr(self, "source_entry", None)
            else {
                vol.Required("router"): str,
                vol.Required("tls", default=values.get("tls", True)): bool,
                **_credentials(),
            }
        )
        options = fields(values)
        options.pop("apply")
        schema = vol.Schema({**connection, vol.Required("hostname"): str, **options})
        return self.async_show_form(
            step_id="domain",
            data_schema=self.add_suggested_values_to_schema(
                schema, {k: v for k, v in values.items() if k != "password"}
            ),
            errors=errors or {},
        )

    def _edit(self, error=None):
        self._draft = None
        self._preview_info = None
        self._can_apply = False
        return self._domain_form(self._inputs, {"base": error} if error else {})

    async def async_step_domain(self, user_input=None):
        if user_input is None:
            return self._domain_form({})
        self._inputs = {k: v for k, v in user_input.items() if k != "password"}
        data = dict(user_input)
        source = getattr(self, "source_entry", None)
        if source:
            data.update(
                {k: source.data[k] for k in ("router", "tls", "username", "password")}
            )
        data["apply"] = False
        try:
            data["hostname"] = name(data["hostname"])
            _set_source(data)
            validate(data)
        except SourceError:
            return self._edit("invalid_source")
        except ValueError:
            return self._edit("invalid_input")
        await self.async_set_unique_id(f"{data['router']}_{data['hostname']}")
        self._abort_if_unique_id_configured()
        self._draft = data
        self._preview_info = None
        self._can_apply = False
        if data["discover"]:
            return await self.async_step_public()
        return await self._check()

    async def async_step_public(self, user_input=None):
        if self._draft is None:
            return self.async_abort(reason="stale")
        if user_input is None:
            return self.async_show_form(
                step_id="public",
                data_schema=vol.Schema({vol.Required("confirm", default=False): bool}),
                description_placeholders={"host": self._draft["hostname"]},
            )
        if user_input.get("confirm") is not True:
            return self._edit()
        return await self._check()

    async def _check(self):
        data = self._draft
        guard = router_guard(self.hass, data["router"])
        async with guard.lock:
            try:
                await guard.load()
            except (HomeAssistantError, OSError):
                return self._edit("journal_error")
            try:
                result = await run(data, guard, preview=True)
            except LoginError:
                return self._edit("invalid_auth")
            except ExclusionError:
                result = dict(
                    status="check_failed",
                    reason="exclusion_error",
                    dns_status="not_checked",
                )
            except (RouterError, *NETWORK_ERRORS):
                return self._edit("cannot_connect")
            result["writes_paused"] = guard.pending is not None
        ru = self.hass.config.language.startswith("ru")
        self._can_apply = (
            result["status"] in ("healthy", "proposed")
            and not result["writes_paused"]
            and result["dns_status"] in ("answer", "empty")
            and not result.get("discovery_incomplete")
        )
        addresses = _comparison(result)
        self._preview_info = dict(
            host=data["hostname"],
            status=result["status"],
            note=(
                ""
                if self._can_apply
                else (
                    "Пока доступно только наблюдение. Исправьте настройки или повторите проверку позже."
                    if ru
                    else "Only monitoring is available. Edit the settings or check again later."
                )
            ),
            current=addresses["current"],
            target=addresses["target"],
            dns=dns_text(result, ru),
            checks=details(result, ru),
            explanation=explanation(result, ru),
            action=describe(result, ru),
        )
        return await self.async_step_preview()

    async def async_step_preview(self, user_input=None):
        if self._draft is None or self._preview_info is None:
            return self.async_abort(reason="stale")
        choices = ["monitor", "edit"]
        if self._can_apply:
            choices.append("automatic")
        if user_input is not None:
            decision = user_input.get("decision")
            if decision == "edit":
                return self._edit()
            if decision not in choices:
                return self.async_abort(reason="stale")
            self._abort_if_unique_id_configured()
            data, self._draft = self._draft, None
            data["apply"] = decision == "automatic"
            return self.async_create_entry(title=data["hostname"], data=data)
        return self.async_show_form(
            step_id="preview",
            data_schema=vol.Schema(
                {
                    vol.Required("decision", default="monitor"): _choice(
                        choices, "decision"
                    )
                }
            ),
            description_placeholders=self._preview_info,
        )

    async def async_step_reauth(self, entry_data):
        return await self.async_step_reauth_confirm()

    async def async_step_reauth_confirm(self, user_input=None):
        entry = self._get_reauth_entry()
        data = entry.data
        errors = {}
        if user_input is not None:
            credentials = {key: user_input[key] for key in ("username", "password")}
            guard = router_guard(self.hass, data["router"])
            try:
                async with guard.lock, router_session() as session:
                    router = Router(session, data)
                    await router.login(credentials["username"], credentials["password"])
                    await router.current()
            except LoginError:
                errors["base"] = "invalid_auth"
            except (RouterError, *NETWORK_ERRORS):
                errors["base"] = "cannot_connect"
            else:
                if (
                    self.hass.config_entries.async_get_entry(entry.entry_id)
                    is not entry
                    or entry.data is not data
                ):
                    return self.async_abort(reason="stale")
                # Loaded entries already reload on data changes via _reload.
                if entry.state is config_entries.ConfigEntryState.LOADED and any(
                    data[k] != v for k, v in credentials.items()
                ):
                    return self.async_update_and_abort(entry, data_updates=credentials)
                return self.async_update_reload_and_abort(
                    entry, data_updates=credentials
                )
        return self.async_show_form(
            step_id="reauth_confirm",
            data_schema=vol.Schema(_credentials(data["username"])),
            description_placeholders={
                "host": data["hostname"],
                "router": data["router"],
            },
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
            choices.extend(("inspect", "history"))
            if supports_reserve({**entry.data, **entry.options}):
                choices.append("reserve")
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

    async def async_step_history(self, user_input=None):
        if user_input is not None:
            return self.async_create_entry(title="", data=self.config_entry.options)
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if coordinator is None or not self._current(coordinator):
            return self.async_abort(reason="stale")
        ru = self.hass.config.language.startswith("ru")
        guard = coordinator.guard
        history = coordinator.history
        warnings = []
        async with guard.lock:
            try:
                await guard.load()
            except (HomeAssistantError, OSError):
                warnings.append(
                    "Журнал защиты недоступен. Проверьте хранилище HA."
                    if ru
                    else "Write journal unavailable. Check HA storage."
                )
            if guard.pending:
                warnings.append(
                    "Запись остановлена. Сначала откройте «Исправления» в HA."
                    if ru
                    else "Writes paused. Open Repairs in HA first."
                )
            await history.load()
            if history.error:
                warnings.append(
                    "История неполна. Проверьте хранилище HA."
                    if ru
                    else "History incomplete. Check HA storage."
                )
            text = history.render(ru)
        return self.async_show_form(
            step_id="history",
            data_schema=vol.Schema({}),
            description_placeholders={
                "host": coordinator.settings["hostname"],
                "warning": " ".join(warnings),
                "history": text,
            },
        )

    async def async_step_reserve(self, user_input=None):
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if (
            coordinator is None
            or not self._current(coordinator)
            or not supports_reserve(coordinator.settings)
        ):
            return self.async_abort(reason="stale")
        data = await coordinator.reserve()
        ru = self.hass.config.language.startswith("ru")
        return self.async_show_form(
            step_id="reserve_result",
            data_schema=vol.Schema({}),
            description_placeholders={
                "host": coordinator.settings["hostname"],
                "time": dt_util.now().isoformat(timespec="seconds"),
                "status": data["status"],
                "checks": details(data, ru),
                "action": reserve_hint(data, ru),
            },
        )

    async def async_step_reserve_result(self, user_input=None):
        return self.async_create_entry(title="", data=self.config_entry.options)

    async def async_step_apply_once(self, user_input=None):
        coordinator = getattr(self.config_entry, "runtime_data", None)
        if (
            coordinator is None
            or not self._current(coordinator)
            or coordinator.settings["apply"]
        ):
            return self.async_abort(reason="stale")
        data = await coordinator.manual()
        if not can_apply_once(data):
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
                options = dict(user_input)
                _set_source(options)
                validate({**current, **options})
            except SourceError:
                errors["base"] = "invalid_source"
            except ValueError:
                errors["base"] = "invalid_input"
            else:
                return self.async_create_entry(title="", data=options)
        return self.async_show_form(
            step_id="settings",
            data_schema=vol.Schema(fields(user_input or current)),
            description_placeholders={"host": current["hostname"]},
            errors=errors,
        )
