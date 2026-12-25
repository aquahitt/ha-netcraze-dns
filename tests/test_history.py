"""Per-entry bounded history of real router transactions."""

from copy import deepcopy
from unittest.mock import patch

import pytest
import pytest_asyncio
from homeassistant.core import HomeAssistant

from custom_components import netcraze_dns as integration

A, B, C = "10.0.0.11", "10.0.0.12", "10.0.0.13"


def result(i, outcome="rolled_back", **changes):
    op = dict(
        old=[A],
        target=[B],
        mode="auto",
        verified=outcome == "updated",
        outcome=outcome,
        causes=[dict(ip=A, reason="timeout", stage="page", http_status=None)],
        failure=None
        if outcome == "updated"
        else dict(reason="dns_mismatch", stage="dns", http_status=None),
    )
    op.update(changes)
    return dict(
        status=outcome, checked_at=f"2026-12-25T03:0{i}:00+00:00", _operation=op
    )


@pytest_asyncio.fixture
async def hass(tmp_path):
    ha = HomeAssistant(str(tmp_path))
    yield ha
    await ha.async_stop(force=True)


@pytest.mark.asyncio
async def test_reload_bounded_and_last_success(hass):
    from custom_components.netcraze_dns.history import History

    for i in range(4):
        h = History(hass, "first")
        data = result(i, "updated" if not i else "rolled_back")
        await h.record(data)
        assert data["rollback_count"] == i
    state = await h.store.async_load()
    assert state["saved"]["at"] == result(0)["checked_at"]
    assert state["last"]["at"] == result(3)["checked_at"]
    assert result(1)["checked_at"] not in str(state)
    assert not await History(hass, "other").store.async_load()
    assert "тайм-аут" in h.render(True) and "timeout" in h.render(False)
    assert "03:00" in h.render(True) and "03:03" in h.render(True)
    from types import SimpleNamespace

    await integration.async_remove_entry(hass, SimpleNamespace(entry_id="first"))
    assert not await History(hass, "first").store.async_load()


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"target": [C]},
        {"old": [C]},
        {"mode": "once"},
        {"failure": dict(reason="dns_error", stage="dns", http_status=None)},
        {"target": [C, B]},
    ],
)
async def test_different_plan_resets(hass, change):
    from custom_components.netcraze_dns.history import History

    h = History(hass, "one")
    await h.record(
        result(0, target=[B, C]) if len(change.get("target", [])) == 2 else result(0)
    )
    data = result(1, **change)
    await h.record(data)
    assert data["rollback_count"] == 1
    await h.record(result(2, **change))
    assert h.state["count"] == 2
    await h.reset()
    assert h.state["count"] == 0 and h.state["last"]["count"] == 2


@pytest.mark.asyncio
async def test_healthy_does_not_write_storage_or_invent_history(hass):
    from custom_components.netcraze_dns.history import History

    h = History(hass, "first")
    with patch.object(type(h.store), "async_save") as save:
        for status in ("healthy", "proposed", "changed_externally"):
            await h.record({"status": status})
        save.assert_not_called()
    assert "Нет сведений" in h.render(True)


@pytest.mark.asyncio
async def test_corrupted_storage_is_ignored(hass):
    from custom_components.netcraze_dns.history import History

    h = History(hass, "first")
    await h.store.async_save(
        {"last": {"old": "not an IP", "target": ["sensitive"], "causes": []}}
    )
    data = {"status": "healthy"}
    await h.record(data)
    assert data["history_error"] and "sensitive" not in h.render(True)


@pytest.mark.asyncio
async def test_failed_rollback_keeps_previous_save(hass):
    from custom_components.netcraze_dns.history import History

    h = History(hass, "first")
    await h.record(result(0, "updated"))
    saved = deepcopy(h.state["saved"])
    await h.record(result(1))
    await h.record(result(2, "rollback_failed"))
    assert h.state["count"] == 0 and h.state["saved"] == saved
    assert "не подтверждён" in h.render(True)


@pytest.mark.asyncio
async def test_stable_proposal_between_manual_attempts(hass):
    from custom_components.netcraze_dns.history import History

    h = History(hass, "manual")
    await h.record(result(1, mode="once"))
    await h.record(dict(status="proposed", current_ips=[A], candidate_ips=[B]))
    data = result(2, mode="once")
    await h.record(data)
    assert data["rollback_count"] == 2
    await h.record(dict(status="proposed", current_ips=[A], candidate_ips=[C]))
    assert h.state["count"] == 0


@pytest.mark.asyncio
async def test_storage_error_in_preview_never_writes(hass):
    from custom_components.netcraze_dns.history import History

    h = History(hass, "broken")
    with (
        patch.object(type(h.store), "async_load", side_effect=OSError),
        patch.object(type(h.store), "async_save") as save,
    ):
        await h.load()
        assert h.error
        assert "No operations" in h.render(False)
        save.assert_not_called()
