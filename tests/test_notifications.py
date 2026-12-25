"""Notification timing, privacy and blueprint compatibility."""

from pathlib import Path
from unittest.mock import patch

import pytest
from homeassistant.components.blueprint.models import Blueprint, BlueprintInputs
from homeassistant.components.blueprint.schemas import BLUEPRINT_SCHEMA
from homeassistant.core import HomeAssistant
from homeassistant.util import yaml

from custom_components.netcraze_dns.config_flow import NetcrazeFlow


@pytest.mark.asyncio
async def test_notify_defaults():
    form = await NetcrazeFlow().async_step_user()
    values = form["data_schema"](
        dict(
            router="192.168.1.1",
            username="me",
            password="secret",
            hostname="test.example.org",
        )
    )
    assert values["notify"] is False and values["notify_after"] == 2


def test_notification_blueprint():
    source = (
        Path(__file__).resolve().parents[1]
        / "blueprints/automation/netcraze_dns/notify.yaml"
    )
    blueprint = Blueprint(
        yaml.load_yaml(str(source)),
        expected_domain="automation",
        schema=BLUEPRINT_SCHEMA,
    )
    assert not blueprint.validate()
    inputs = BlueprintInputs(
        blueprint,
        {"use_blueprint": {"input": {"sensor": "sensor.test", "phone": "abc123"}}},
    )
    inputs.validate()
    config = inputs.async_substitute()
    assert config["triggers"][0]["entity_id"] == "sensor.test"
    assert config["triggers"][0]["attribute"] == "checked_at"
    assert config["actions"][0]["device_id"] == "abc123"
    assert "notice_message" in config["actions"][0]["message"]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "statuses,expected",
    [
        (["healthy", "no_candidate", "healthy", "healthy"], []),
        (
            ["proposed", "proposed", "no_candidate", "healthy", "healthy"],
            ["proposal", "recovered"],
        ),
        (
            [
                "no_candidate",
                "check_failed",
                "dns_mismatch",
                "proposed",
                "updated",
                "healthy",
            ],
            ["problem", "recovered"],
        ),
        (
            ["rollback_failed", "rollback_failed", "check_failed", "healthy"],
            ["critical", "recovered"],
        ),
        (
            ["invalid_auth", "invalid_auth", "rollback_failed", "healthy"],
            ["problem", "critical", "recovered"],
        ),
        (["updated", "healthy", "healthy"], ["updated"]),
    ],
)
async def test_notifications(tmp_path, statuses, expected):
    from custom_components.netcraze_dns.notifications import Notifications

    hass = HomeAssistant(str(tmp_path))
    notifier = Notifications(hass, "test_entry")
    events = []
    with patch(
        "homeassistant.components.persistent_notification.async_create"
    ) as notify:
        for status in statuses:
            data = {
                "status": status,
                "explanation": "reason",
                "next_action": "hint",
                "automatic": False,
            }
            await notifier.process(
                data,
                dict(
                    hostname="abc.example.org",
                    password="super-secret",
                    notify=True,
                    notify_after=2,
                ),
            )
            if data.get("notice"):
                events.append(data["notice"])
                assert (
                    data["notice_message"]
                    and "super-secret" not in data["notice_message"]
                )
        assert events == expected and notify.call_count == len(expected)
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_no_duplicates_after_reload_and_opt_out(tmp_path):
    from custom_components.netcraze_dns.notifications import Notifications

    hass = HomeAssistant(str(tmp_path))
    settings = {"hostname": "abc.example.org", "notify": False, "notify_after": 1}
    with patch("homeassistant.components.persistent_notification.async_create") as send:
        first = {
            "status": "no_candidate",
            "explanation": "timeout",
            "next_action": "hint",
        }
        await Notifications(hass, "test_entry").process(first, settings)
        assert first["notice"] == "problem"
        next_result = {"status": "check_failed"}
        await Notifications(hass, "test_entry").process(next_result, settings)
        assert not next_result.get("notice")
        send.assert_not_called()
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_blueprint_templates(tmp_path):
    from homeassistant.core import State
    from homeassistant.helpers.template import Template

    hass = HomeAssistant(str(tmp_path))
    source = (
        Path(__file__).resolve().parents[1]
        / "blueprints/automation/netcraze_dns/notify.yaml"
    )
    spec = yaml.load_yaml(str(source))
    condition = Template(spec["conditions"][0]["value_template"], hass)
    message = Template(spec["actions"][0]["message"], hass)
    for attrs, expected in [
        ({}, False),
        ({"notice": "critical", "notice_message": "test"}, True),
    ]:
        variables = {"trigger": {"to_state": State("sensor.test", "healthy", attrs)}}
        assert condition.async_render(variables) is expected
        if expected:
            assert "test" in message.async_render(variables)
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_unreadable_notification_state_preserves_update(tmp_path):
    from custom_components.netcraze_dns.notifications import Notifications

    hass = HomeAssistant(str(tmp_path))
    notifier = Notifications(hass, "test_bad_store")
    with patch.object(type(notifier.store), "async_load", return_value=["unexpected"]):
        data = dict(status="updated", explanation="changed", next_action="check device")
        await notifier.process(data, {})
        assert data["status"] == "updated" and data["notice"] == "updated"
    await hass.async_stop(force=True)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "series,threshold,expected",
    [
        (
            "failure failure offer offer offer failure failure healthy healthy",
            2,
            ["problem", "proposal", "problem", "recovered"],
        ),
        (
            "offer offer failure failure offer offer saved healthy",
            2,
            ["proposal", "problem", "proposal", "recovered"],
        ),
        (
            "failure failure offer failure offer failure offer offer healthy",
            2,
            ["problem", "proposal", "recovered"],
        ),
        (
            "offer offer dns_error dns_error offer offer healthy",
            2,
            ["proposal", "problem", "proposal", "recovered"],
        ),
        (
            "failure offer auto offer saved healthy",
            1,
            ["problem", "proposal", "problem", "proposal", "recovered"],
        ),
        (
            "offer offer failure critical critical pause offer healthy",
            2,
            ["proposal", "critical", "recovered"],
        ),
        (
            "failure failure offer pause offer offer healthy",
            2,
            ["problem", "proposal", "recovered"],
        ),
        ("offer offer offer auto offer auto healthy", 2, ["proposal", "recovered"]),
        ("failure failure offer offer", 1, ["problem", "proposal"]),
    ],
)
async def test_action_changes_survive_restart(tmp_path, series, threshold, expected):
    from custom_components.netcraze_dns.notifications import Notifications

    hass = HomeAssistant(str(tmp_path))
    hass.config.language = "ru"
    codes = dict(
        failure="no_candidate",
        offer="proposed",
        healthy="healthy",
        saved="updated",
        dns_error="proposed",
        auto="proposed",
        pause="proposed",
        critical="rollback_failed",
    )
    events = []
    with patch("homeassistant.components.persistent_notification.async_create") as send:
        for i, key in enumerate(series.split()):
            # Reload from disk even in the middle of a transition.
            notifier = Notifications(hass, "one")
            item = dict(
                status=codes[key],
                writes_paused=key in ("critical", "pause"),
                automatic=key == "auto",
                dns_status="error" if key == "dns_error" else "answer",
                candidate_ips=[f"10.0.0.{i}"],
                explanation="result",
                next_action="hint",
            )
            await notifier.process(
                item,
                dict(notify_after=threshold, hostname="media.example.org", notify=True),
            )
            assert "10.0." not in str(notifier.state)
            if item.get("notice"):
                if item["notice"] == "proposal":
                    assert "один раз" in item["notice_message"]
                if item["notice"] == "problem" and events and events[-1] == "proposal":
                    assert "недоступ" in item["notice_message"]
                events.append(item["notice"])
        assert events == expected
        assert {c.kwargs["notification_id"] for c in send.call_args_list} == {
            "netcraze_dns_alert_one"
        }
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_transition_reset_and_threshold_change(tmp_path):
    from custom_components.netcraze_dns.notifications import Notifications

    hass = HomeAssistant(str(tmp_path))
    n = Notifications(hass, "old")
    await n.store.async_save({"active": "problem"})

    def proposed():
        return dict(
            status="proposed", automatic=False, explanation="why", next_action="how"
        )

    first = proposed()
    await n.process(first, {"notify_after": 3})
    assert "notice" not in first
    await n.process(dict(proposed(), writes_paused=True), {"notify_after": 3})
    second = proposed()
    await n.process(second, {"notify_after": 2})
    assert "notice" not in second
    third = proposed()
    await n.process(third, {"notify_after": 2})
    assert third["notice"] == "proposal"
    await hass.async_stop(force=True)
