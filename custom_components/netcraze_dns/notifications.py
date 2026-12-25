"""One alert per incident, with immediate escalation and verified recovery."""

import logging

from homeassistant.components import persistent_notification
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store

_LOGGER = logging.getLogger(__name__)

_TITLES = {
    "critical": (
        "Запись остановлена. Проверьте роутер",
        "Writes paused. Check the router",
    ),
    "problem": ("Нужна проверка", "Check required"),
    "proposal": ("Найдена замена", "Replacement proposed"),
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
        if isinstance(stored, dict):
            if stored.get("active") in ("problem", "proposal", "critical"):
                return {"active": stored["active"]}
            if isinstance(stored.get("count"), int) and 0 < stored["count"] < 10:
                return {"count": stored["count"]}
        return {}

    async def process(self, data, settings):
        if self.state is None:
            self.state = await self._load()
        state, event = self._advance(data, settings.get("notify_after", 2))
        if state != self.state:
            self.state = state
            try:
                await self.store.async_save(state)
            except (HomeAssistantError, OSError):
                _LOGGER.exception("Cannot save DNS notification state")
        if not event:
            return
        title = _TITLES[event][0 if self.hass.config.language.startswith("ru") else 1]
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
        if data.get("writes_paused") and data.get("reason") != "journal_error":
            # Repairs covers the entire router. Don't repeat it on every sibling.
            return self.state, None
        if status in ("healthy", "updated"):
            if active:
                return {}, "recovered"
            return {}, "updated" if status == "updated" else None
        if active:
            return self.state, None
        count = self.state.get("count", 0) + 1
        if count < threshold:
            return {"count": count}, None
        event = "proposal" if status == "proposed" else "problem"
        return {"active": event}, event
