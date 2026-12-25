"""HA diagnostics allowlist. Never include the settings or network identities."""

_FIELDS = (
    "status",
    "stage",
    "reason",
    "http_status",
    "dns_status",
    "pinned_count",
    "max_active",
    "discovery_incomplete",
    "writes_paused",
    "strict_retry_paused",
    "automatic",
)
_CHECK_FIELDS = ("role", "stage", "reason", "ok", "attempts", "http_status")


async def async_get_config_entry_diagnostics(hass, entry):
    data = getattr(getattr(entry, "runtime_data", None), "data", None) or {}
    return {
        **{key: data[key] for key in _FIELDS if key in data},
        "checks": [
            {key: item[key] for key in _CHECK_FIELDS}
            for item in data.get("_checks", [])
        ],
    }
