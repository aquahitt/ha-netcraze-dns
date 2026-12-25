"""Debounced changes in available actions, with immediate escalation and verified recovery."""

import logging

from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

from .monitor import can_apply_once

_LOGGER = logging.getLogger(__name__)

_TITLES = {
    "critical": (
        "Запись остановлена. Проверьте роутер",
        "Writes paused. Check the router",
    ),
    "problem": ("Нужна проверка", "Check required"),
    "proposal": (
        "Доступна замена. В HA можно применить предложение один раз",
        "Replacement available. Review and apply once in HA",
    ),
    "unavailable": (
        "Разовая замена сейчас недоступна",
        "One-time replacement is currently unavailable",
    ),
    "updated": ("DNS обновлён", "DNS updated"),
    "recovered": ("Проверка снова проходит", "Checks recovered"),
}


class Notifications:
    def __init__(self, hass, entry_id):
        self.hass = hass
        self.key = f"netcraze_dns_alert_{entry_id}"
        self.store = Store(hass, 1, self.key)
        self.state = None

    async def _load(self):
        try:
            stored = await self.store.async_load()
        except (HomeAssistantError, OSError):
            _LOGGER.exception("Cannot read DNS notification state")
            return {}
        if not isinstance(stored, dict):
            return {}
        state = {}
        active = stored.get("active")
        if active in ("problem", "proposal", "critical"):
            state["active"] = active
        count = stored.get("count")
        if type(count) is int and 0 < count < 10:
            if not state:
                state["count"] = count
            elif stored.get("pending") in ("problem", "proposal"):
                state.update(count=count, pending=stored["pending"])
        return state

    async def process(self, data, settings):
        if self.state is None:
            self.state = await self._load()
        previous = self.state.get("active")
        state, event = self._advance(data, settings.get("notify_after", 2))
        if state != self.state:
            self.state = state
            try:
                await self.store.async_save(state)
            except (HomeAssistantError, OSError):
                _LOGGER.exception("Cannot save DNS notification state")
        if not event:
            return
        title_key = (
            "unavailable" if previous == "proposal" and event == "problem" else event
        )
        title = _TITLES[title_key][
            0 if self.hass.config.language.startswith("ru") else 1
        ]
        message = f"{title}. {data['explanation']}. {data['next_action']}"
        data.update(notice=event, notice_message=message)
        if settings.get("notify", False):
            persistent_notification.async_create(
                self.hass,
                message,
                title=f"DNS · {settings['hostname']}",
                notification_id=self.key,
            )

    def _advance(self, data, threshold):
        status = data["status"]
        active = self.state.get("active")
        if status == "rollback_failed" or data.get("_interrupted"):
            return {"active": "critical"}, None if active == "critical" else "critical"
        if data.get("writes_paused") and (
            active == "critical" or data.get("reason") != "journal_error"
        ):
            # A router-wide pause interrupts any pending change on sibling entries.
            return ({"active": active} if active else {}), None
        if status in ("healthy", "updated"):
            if active:
                return {}, "recovered"
            return {}, "updated" if status == "updated" else None
        event = "proposal" if can_apply_once(data) else "problem"
        if active == event:
            return {"active": active}, None
        # The first alarm still counts consecutive unhealthy checks of any kind.
        # Later changes must persist in the same new category for the full threshold.
        count = (
            self.state.get("count", 0)
            if not active or self.state.get("pending") == event
            else 0
        )
        if count + 1 < threshold:
            pending = {"active": active, "pending": event} if active else {}
            return {**pending, "count": count + 1}, None
        return {"active": event}, event
