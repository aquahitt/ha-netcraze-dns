"""Per-router write journal. The caller holds the router lock throughout."""

import asyncio
from datetime import UTC, datetime
from pathlib import Path

import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.json import save_json
from homeassistant.util.json import load_json

from .router import name

_JOURNAL = vol.Schema(
    {
        vol.Required("pending"): vol.Any(
            None,
            vol.Schema(
                {"host": vol.All(str, name), "old": [str], "new": [str], "at": str},
                required=True,
            ),
        ),
        vol.Required("strict"): {str: vol.ExactSequence([[str], [str]])},
    },
)


class WriteGuard:
    def __init__(self, path: Path):
        self.path = path
        self.lock = asyncio.Lock()
        self.pending = None
        self.strict = {}

    async def load(self):
        data = await asyncio.to_thread(
            load_json, self.path, {"pending": None, "strict": {}}
        )
        try:
            data = _JOURNAL(data)
        except vol.Invalid as err:
            raise HomeAssistantError("Invalid Netcraze DNS write journal") from err
        self.pending = data["pending"]
        self.strict = data["strict"]

    def _write(self, data):
        # A failed write must propagate before the first router command.
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            save_json(str(self.path), data, private=True, atomic_writes=True)
        except OSError as err:
            raise HomeAssistantError("Cannot write Netcraze DNS journal") from err

    async def _save(self, pending, strict):
        data = {"pending": pending, "strict": strict}
        write = asyncio.create_task(asyncio.to_thread(self._write, data))
        try:
            await asyncio.shield(write)
        except asyncio.CancelledError:
            # Do not release the lock while the executor can still replace the file.
            await write
            self.pending, self.strict = pending, strict
            raise
        self.pending, self.strict = pending, strict

    async def begin(self, host, old, target):
        if self.pending is not None:
            raise HomeAssistantError("Router writes paused")
        await self._save(
            {
                "host": host,
                "old": list(old),
                "new": list(target),
                "at": datetime.now(UTC).isoformat(),
            },
            self.strict,
        )

    async def finish(self, *, strict_mismatch=False):
        attempt = self.pending
        strict = self.strict.copy()
        host = attempt["host"]
        if strict_mismatch:
            strict[host] = [attempt["old"], sorted(attempt["new"])]
        else:
            strict.pop(host, None)
        await self._save(None, strict)

    async def reset_strict(self, host):
        if host in self.strict:
            strict = self.strict.copy()
            del strict[host]
            await self._save(self.pending, strict)
