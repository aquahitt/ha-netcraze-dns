"""Local, bounded operation history. Never used to authorize or retry a write."""

import logging
from ipaddress import IPv4Address

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from .summary import _REASON, explanation

_LOGGER = logging.getLogger(__name__)


def _reason(value):
    if value["reason"] == "http_status" and value["http_status"] is None:
        raise vol.Invalid("missing HTTP code")
    return value


_IP = vol.All(str, vol.Coerce(IPv4Address), vol.Coerce(str))
_DETAIL = vol.All(
    vol.Schema(
        {
            vol.Required("reason"): vol.In((*_REASON, "http_status")),
            vol.Required("stage"): vol.In(
                ("policy", "router", "dns", "page", "asset", "selection")
            ),
            vol.Required("http_status"): vol.Any(None, int),
            vol.Optional("ip"): _IP,
        }
    ),
    _reason,
)
_RECORD = vol.Schema(
    {
        "old": [_IP],
        "target": [_IP],
        "at": vol.All(
            str, dt_util.parse_datetime, vol.IsTrue(), lambda value: value.isoformat()
        ),
        "mode": vol.In(("auto", "once")),
        "outcome": vol.In(("updated", "rolled_back", "rollback_failed")),
        "count": vol.All(int, vol.Range(min=0)),
        "causes": vol.All([_DETAIL], vol.Length(min=1)),
        "failure": vol.Any(None, _DETAIL),
        "verified": bool,
    },
    required=True,
)
_STATE = vol.Schema(
    {
        vol.Optional("last"): _RECORD,
        vol.Optional("saved"): _RECORD,
        vol.Required("count"): vol.All(int, vol.Range(min=0)),
    }
)


def _same_attempt(previous, operation):
    return all(
        previous.get(k) == operation[k]
        for k in ("mode", "old", "target", "causes", "failure")
    )


def _mode(record, ru):
    if record["mode"] == "once":
        return "Разовая замена" if ru else "One-time change"
    return "Автозапись" if ru else "Automatic write"


def _why(record, ru, *, include_ips=False):
    parts = []
    for cause in record["causes"]:
        label = explanation(cause, ru)
        if include_ips and "ip" in cause:
            label = f"{cause['ip']} — {label}"
        if label not in parts:
            parts.append(label)
    if not include_ips and len(parts) > 2:
        parts = parts[:2] + ["…"]
    return ", ".join(parts)


def streak_text(count, ru):
    return f"Откатов подряд — {count}." if ru else f"Consecutive rollbacks — {count}."


def operation_message(data, ru):
    op = data["_operation"]
    summary = f"{_mode(op, ru)} · {_why(op, ru)}."
    if op["outcome"] == "updated":
        return summary + (
            " DNS проверен, настройки сохранены"
            if ru
            else " DNS verified, settings saved"
        )
    if op["outcome"] == "rollback_failed":
        return summary + (" Откат не подтверждён" if ru else " Rollback not confirmed")
    return summary + " " + explanation(op["failure"], ru)


def _block(record, ru):
    old = ", ".join(record["old"]) or "—"
    target = ", ".join(record["target"])
    lines = [
        f"**{_mode(record, ru)} · {record['at']}**",
        f"{old} → {target}",
        _why(record, ru, include_ips=True),
    ]
    outcome = record["outcome"]
    if record["failure"]:
        if record["verified"]:
            lines.append(
                "DNS и сайт прошли проверку." if ru else "DNS and site checks passed."
            )
        failure = record["failure"]
        prefix = f"{failure['ip']} — " if "ip" in failure else ""
        lines.append(prefix + explanation(failure, ru))
    if outcome == "updated":
        lines.append(
            "DNS проверен, настройки сохранены."
            if ru
            else "DNS verified, settings saved."
        )
    elif outcome == "rolled_back":
        lines.append("Откат подтверждён." if ru else "Rollback confirmed.")
        if record["count"] > 1:
            lines.append(streak_text(record["count"], ru))
    else:
        lines.append("Откат не подтверждён." if ru else "Rollback not confirmed.")
    return "  \n".join(lines)


class History:
    def __init__(self, hass, entry_id):
        self.store = Store(hass, 1, f"netcraze_dns_history_{entry_id}", private=True)
        self.state = {"count": 0}
        self.loaded = False
        self.error = False

    async def load(self):
        if self.loaded:
            return
        try:
            stored = await self.store.async_load()
            if stored is not None:
                self.state = _STATE(stored)
        except (HomeAssistantError, OSError, vol.Invalid, ValueError):
            self.error = True
            _LOGGER.warning("Cannot read DNS operation history")
        self.loaded = True

    async def _save(self, state):
        self.state = state
        try:
            await self.store.async_save(state)
        except (HomeAssistantError, OSError):
            self.error = True
            _LOGGER.warning("Cannot persist DNS operation history")
        else:
            self.error = False

    async def reset(self):
        await self.load()
        if self.state["count"]:
            await self._save(dict(self.state, count=0))

    async def record(self, data):
        await self.load()
        op = data.get("_operation")
        if op is not None:
            count = 0
            if op["outcome"] == "rolled_back":
                count = 1
                if self.state["count"] and _same_attempt(
                    self.state.get("last", {}), op
                ):
                    count += self.state["count"]
            last = dict(op, at=data["checked_at"], count=count)
            state = dict(self.state, last=last, count=count)
            if op["outcome"] == "updated":
                state["saved"] = last
            await self._save(state)
        elif self.state["count"]:
            last = self.state.get("last", {})
            changed_plan = data["status"] == "proposed" and (
                data.get("current_ips") != last.get("old")
                or data.get("candidate_ips") != last.get("target")
            )
            if (
                changed_plan
                or data.get("_interrupted")
                or data["status"]
                in ("healthy", "changed_externally", "no_candidate", "protected")
            ):
                await self.reset()
        saved = self.state.get("saved")
        if saved:
            data["last_change_at"] = saved["at"]
            data["last_change_reason"] = (
                saved["causes"][0]["reason"]
                if len(saved["causes"]) == 1
                else "multiple"
            )
        data["rollback_count"] = self.state["count"]
        if self.error:
            data["history_error"] = True

    def render(self, ru):
        last = self.state.get("last")
        if not last:
            return (
                "Нет сведений об операциях с момента установки 0.6.0."
                if ru
                else "No operations recorded since installing 0.6.0."
            )
        title = "Последняя попытка" if ru else "Last attempt"
        saved = self.state.get("saved")
        if last == saved:
            title = "Последнее сохранение" if ru else "Last save"
        blocks = [title, _block(last, ru)]
        if saved and saved != last:
            blocks.extend(
                ["Последнее сохранение" if ru else "Last save", _block(saved, ru)]
            )
        return "\n\n".join(blocks)
