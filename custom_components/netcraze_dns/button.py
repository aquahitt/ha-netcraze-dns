"""DNS button."""

from homeassistant.components.button import ButtonEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([DNSButtonEntity(entry)])


class DNSButtonEntity(CoordinatorEntity, ButtonEntity):
    _attr_icon = "mdi:refresh"

    def __init__(self, entry):
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.unique_id}_button"
        self._attr_name = f"DNS {entry.title} check"
        if entry.runtime_data.settings["apply"]:
            ru = entry.runtime_data.hass.config.language.startswith("ru")
            self._attr_name += " · автозапись" if ru else " · automatic writes"

    async def async_press(self):
        await self.coordinator.async_request_refresh()
