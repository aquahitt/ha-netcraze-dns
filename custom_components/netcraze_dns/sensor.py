"""DNS sensor."""

from homeassistant.components.sensor import SensorEntity
from homeassistant.helpers.update_coordinator import CoordinatorEntity


async def async_setup_entry(hass, entry, async_add_entities):
    async_add_entities([DNSSensorEntity(entry)])


class DNSSensorEntity(CoordinatorEntity, SensorEntity):
    _attr_icon = "mdi:dns"

    def __init__(self, entry):
        super().__init__(entry.runtime_data)
        self._attr_unique_id = f"{entry.unique_id}_sensor"
        self._attr_name = f"DNS {entry.title} status"

    @property
    def native_value(self):
        return self.coordinator.data["status"]

    @property
    def extra_state_attributes(self):
        return {
            k: v
            for k, v in self.coordinator.data.items()
            if k != "status" and not k.startswith("_")
        }
