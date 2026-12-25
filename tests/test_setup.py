"""First checks and per-entry credential recovery with HA Core."""

from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
import voluptuous as vol
from homeassistant import config_entries
from homeassistant.core import HomeAssistant

from custom_components import netcraze_dns as integration
from custom_components.netcraze_dns import config_flow, monitor
from custom_components.netcraze_dns.router import Router
from custom_components.netcraze_dns.summary import describe

A, B = "1.1.1.1", "8.8.8.8"
BASE = dict(
    router="192.168.1.1",
    hostname="media.example.org",
    username="user",
    password="private-secret",
    candidates=B,
)


@pytest_asyncio.fixture
async def flow(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    hass.config.language = "ru"
    f = config_flow.NetcrazeFlow()
    f.hass = hass
    monkeypatch.setattr(f, "async_set_unique_id", AsyncMock())
    monkeypatch.setattr(f, "_abort_if_unique_id_configured", lambda: None)
    monkeypatch.setattr(Router, "login", AsyncMock())
    monkeypatch.setattr(Router, "current", AsyncMock(return_value=(A,)))
    monkeypatch.setattr(Router, "replace", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(Router, "save", AsyncMock(side_effect=AssertionError))
    monkeypatch.setattr(monitor, "router_dns", AsyncMock(return_value={A}))
    monkeypatch.setattr(
        monitor, "discover", AsyncMock(return_value=monitor.Discovery([B], True))
    )

    async def probe(web, c, ip):
        assert integration.router_guard(hass, c["router"]).lock.locked()
        return monitor.Probe(reason="timeout") if ip == A else monitor.Probe()

    monkeypatch.setattr(monitor, "probe", probe)
    yield f
    Router.replace.assert_not_called()
    Router.save.assert_not_called()
    await hass.async_stop(force=True)


async def submit(flow, **changes):
    schema = (await flow.async_step_user())["data_schema"]
    return await flow.async_step_domain(schema(BASE | changes))


@pytest.mark.asyncio
async def test_preview_read_only(flow, monkeypatch):
    process = AsyncMock()
    monkeypatch.setattr(integration.Notifications, "process", process)
    monitor.router_dns.side_effect = [{"9.9.9.9"}, {A}]
    form = await submit(flow, avoid="other.example.org")
    assert form["step_id"] == "preview"
    info = form["description_placeholders"]
    assert info["current"] == A and info["target"] == B and info["dns"] == A
    assert "тайм-аут" in info["checks"] and BASE["password"] not in str(form)
    assert monitor.router_dns.await_args_list[0].args[1] == "other.example.org"
    monitor.discover.assert_not_called()
    process.assert_not_called()
    assert not integration.router_guard(flow.hass, BASE["router"]).path.exists()
    result = await flow.async_step_preview(form["data_schema"]({}))
    assert not result["data"]["apply"] and not result["data"]["discover"]
    assert "ip_source" not in result["data"]


@pytest.mark.asyncio
@pytest.mark.parametrize("source,ips", [("public", ""), ("mixed", B)])
async def test_public_consent(flow, source, ips):
    form = await submit(flow, ip_source=source, candidates=ips)
    assert (
        form["step_id"] == "public"
        and form["description_placeholders"]["host"] == BASE["hostname"]
    )
    monitor.discover.assert_not_called()
    assert (await flow.async_step_public({"confirm": False}))["step_id"] == "domain"
    monitor.discover.assert_not_called()
    await submit(flow, ip_source=source, candidates=ips)
    form = await flow.async_step_public({"confirm": True})
    monitor.discover.assert_awaited_once()
    result = await flow.async_step_preview(
        form["data_schema"]({"decision": "automatic"})
    )
    assert result["data"]["apply"] and result["data"]["discover"]
    assert result["data"]["candidates"] == ips


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "source,ips,domain",
    [
        ("manual", "", "a.example"),
        ("mixed", "", "a.example"),
        ("public", A, "a.example"),
        ("public", "", "a.home.arpa"),
    ],
)
async def test_bad_source(flow, source, ips, domain):
    form = await submit(flow, ip_source=source, candidates=ips, hostname=domain)
    assert form["errors"] and form["step_id"] == "domain"
    monitor.discover.assert_not_called()
    Router.login.assert_not_called()


@pytest.mark.asyncio
@pytest.mark.parametrize("issue", ["paused", "no_candidate", "dns", "partial"])
async def test_uncertain_preview(flow, monkeypatch, issue):
    if issue == "paused":
        guard = integration.router_guard(flow.hass, BASE["router"])
        await guard.begin("other.example.org", (A,), (B,))
    if issue == "dns":
        monitor.router_dns.side_effect = TimeoutError
    if issue == "no_candidate":
        monkeypatch.setattr(
            monitor,
            "probe",
            AsyncMock(return_value=monitor.Probe("page", "http_status", 301)),
        )
    if issue == "partial":
        monitor.discover.return_value = monitor.Discovery([B], False)
        await submit(flow, ip_source="public", candidates="")
        form = await flow.async_step_public({"confirm": True})
    else:
        form = await submit(flow)
    if issue == "no_candidate":
        assert "перенаправлен" in form["description_placeholders"]["action"]
    with pytest.raises(vol.Invalid):
        form["data_schema"]({"decision": "automatic"})
    result = await flow.async_step_preview({"decision": "monitor"})
    assert not result["data"]["apply"]


@pytest.mark.asyncio
async def test_edit(flow):
    await submit(flow)
    edit = await flow.async_step_preview({"decision": "edit"})
    assert edit["step_id"] == "domain" and BASE["password"] not in str(edit)
    assert (await flow.async_step_preview({"decision": "automatic"}))["type"] == "abort"


@pytest.mark.parametrize(
    "status,reason,code,word",
    [
        ("healthy", "ok", 200, "IPv6"),
        ("updated", "updated", 200, "кэш"),
        ("invalid_auth", "invalid_auth", None, "авториз"),
        ("no_candidate", "http_status", 403, "вход"),
        ("no_candidate", "http_status", 404, "путь"),
    ],
)
def test_guidance(status, reason, code, word):
    assert word in describe(dict(status=status, reason=reason, http_status=code), True)


@pytest.mark.asyncio
async def test_ha_setup_manager_edit_and_cancel(flow, monkeypatch):
    manager = flow.hass.config_entries.flow
    f = config_flow.NetcrazeFlow()
    f.init_step = "user"
    monkeypatch.setattr(type(manager), "async_create_flow", AsyncMock(return_value=f))
    result = await manager.async_init(integration.DOMAIN, context={"source": "user"})
    key = result["flow_id"]
    preview = await manager.async_configure(key, BASE)
    assert preview["step_id"] == "preview"
    assert (await manager.async_configure(key, {"decision": "edit"}))[
        "step_id"
    ] == "domain"
    public = await manager.async_configure(
        key, BASE | {"hostname": "second.example.org", "ip_source": "mixed"}
    )
    assert public["step_id"] == "public"
    monitor.discover.assert_not_called()
    preview = await manager.async_configure(key, {"confirm": True})
    assert preview["description_placeholders"]["host"] == "second.example.org"
    manager.async_abort(key)
    assert not flow.hass.config_entries.async_entries(integration.DOMAIN)


@pytest.mark.asyncio
async def test_automatic_start_rechecks_after_preview(flow, monkeypatch):
    from types import MappingProxyType

    form = await submit(flow)
    assert form["description_placeholders"]["target"] == B
    result = await flow.async_step_preview({"decision": "automatic"})
    entry = config_entries.ConfigEntry(
        data=result["data"],
        discovery_keys=MappingProxyType({}),
        domain=integration.DOMAIN,
        version=1,
        minor_version=1,
        state=config_entries.ConfigEntryState.SETUP_IN_PROGRESS,
        options={},
        source="user",
        subentries_data=None,
        title=BASE["hostname"],
        unique_id="test",
    )
    monkeypatch.setattr(monitor, "probe", AsyncMock(return_value=monitor.Probe()))
    monkeypatch.setattr(
        config_entries.ConfigEntries, "async_forward_entry_setups", AsyncMock()
    )
    await integration.async_setup_entry(flow.hass, entry)
    assert entry.runtime_data.data["status"] == "healthy"
    assert entry.runtime_data.data["current_ips"] == [A]
    await entry.runtime_data.async_shutdown()


@pytest.mark.asyncio
async def test_no_public_lookup_for_manual_mode(flow):
    await submit(flow, hostname="server.home.arpa")
    monitor.discover.assert_not_called()
    monitor.router_dns.assert_awaited_once_with(BASE["router"], "server.home.arpa")


@pytest.mark.asyncio
async def test_cannot_confirm_when_preview_failed(flow):
    Router.login.side_effect = TimeoutError
    form = await submit(flow)
    assert form["errors"]["base"] == "cannot_connect"
    assert (await flow.async_step_preview({"decision": "automatic"}))["type"] == "abort"


@pytest.mark.asyncio
async def test_unreadable_journal_blocks_preview(flow, monkeypatch):
    from homeassistant.exceptions import HomeAssistantError

    guard = integration.router_guard(flow.hass, BASE["router"])
    monkeypatch.setattr(guard, "load", AsyncMock(side_effect=HomeAssistantError))
    form = await submit(flow)
    assert form["errors"] == {"base": "journal_error"}
    Router.login.assert_not_called()
