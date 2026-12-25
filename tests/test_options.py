"""Exercise real HA options flow and router transaction boundaries."""

import asyncio
from types import MappingProxyType, SimpleNamespace
from unittest.mock import AsyncMock

import pytest
import pytest_asyncio
from homeassistant import config_entries
from homeassistant.core import HomeAssistant

from custom_components import netcraze_dns as integration
from custom_components.netcraze_dns import config_flow, monitor
from custom_components.netcraze_dns.router import Router

A, B, C = "1.1.1.1", "8.8.8.8", "9.9.9.9"


@pytest_asyncio.fixture
async def setup(tmp_path, monkeypatch):
    hass = HomeAssistant(str(tmp_path))
    hass.config_entries = config_entries.ConfigEntries(hass, {})
    hass.config.language = "ru"
    entry = config_entries.ConfigEntry(
        data=dict(
            router="192.168.1.1",
            hostname="test.example.org",
            username="api",
            password="private-secret",
            scheme="https",
            tls=True,
            path="/",
            candidates=f"{B},{C}",
            avoid="other.example.org",
            discover=False,
            interval=30,
            apply=False,
            max_active=1,
        ),
        discovery_keys=MappingProxyType({}),
        domain=integration.DOMAIN,
        version=1,
        minor_version=1,
        state=config_entries.ConfigEntryState.SETUP_IN_PROGRESS,
        options={},
        source="user",
        subentries_data=None,
        title="test.example.org",
        unique_id="fixture",
    )
    state = SimpleNamespace(
        records=(A,),
        bad={A},
        changes=[],
        saved=[],
        excluded={"4.4.4.4"},
        entry=entry,
        hass=hass,
    )

    async def replace(router, expected, target):
        assert state.records == expected
        assert not entry.data["apply"] and not entry.options.get("apply")
        state.changes.append((expected, target))
        state.records = target
        router.recoverable = (target,)
        return target

    async def current(router):
        return state.records

    async def save(router):
        state.saved.append(state.records)

    async def dns(ip, host):
        return state.excluded if host == "other.example.org" else set(state.records)

    async def probe(web, c, ip):
        return monitor.Probe(reason="timeout") if ip in state.bad else monitor.Probe()

    monkeypatch.setattr(Router, "login", AsyncMock())
    monkeypatch.setattr(Router, "current", current)
    monkeypatch.setattr(Router, "replace", replace)
    monkeypatch.setattr(Router, "save", save)
    monkeypatch.setattr(monitor, "probe", probe)
    monkeypatch.setattr(monitor, "router_dns", dns)
    monkeypatch.setattr(
        config_entries.ConfigEntries, "async_forward_entry_setups", AsyncMock()
    )
    hass.config_entries._entries[entry.entry_id] = entry
    await integration.async_setup_entry(hass, entry)
    object.__setattr__(entry, "state", config_entries.ConfigEntryState.LOADED)
    flow = config_flow.DNSOptions()
    flow.hass = hass
    flow.handler = entry.entry_id
    state.flow = flow
    yield state
    await entry.runtime_data.async_shutdown()
    await hass.async_stop(force=True)


@pytest.mark.asyncio
async def test_menu_and_inspection(setup):
    s = setup
    assert (await s.flow.async_step_init())["menu_options"] == [
        "inspect",
        "history",
        "reserve",
        "apply_once",
        "settings",
    ]
    form = await s.flow.async_step_inspect()
    assert form["step_id"] == "result"
    text = str(form["description_placeholders"])
    assert (
        "тайм-аут" in text.lower()
        and A in text
        and B in text
        and "private-secret" not in text
    )
    assert not s.changes
    assert "apply" in (await s.flow.async_step_settings())["data_schema"].schema
    assert s.entry.runtime_data.data["reason"] == "timeout"


@pytest.mark.asyncio
async def test_confirm_exactly_once(setup):
    s = setup
    form = await s.flow.async_step_apply_once()
    assert form["step_id"] == "confirm"
    info = form["description_placeholders"]
    assert info["remove"] == A and info["add"] == B and info["keep"] == "—"
    assert not s.changes
    unconfirmed = await s.flow.async_step_confirm({"confirm": False})
    assert unconfirmed["errors"] and not s.changes
    results = await asyncio.gather(
        *(s.flow.async_step_confirm({"confirm": True}) for _ in range(2))
    )
    assert s.saved == [(B,)] and s.changes == [((A,), (B,))]
    assert any(B in str(r.get("description_placeholders")) for r in results)
    assert s.entry.runtime_data.data["status"] == "updated"
    assert s.entry.runtime_data.data["automatic"] is False and not s.entry.options
    s.bad.add(B)
    assert (await s.entry.runtime_data.update_method())["status"] == "proposed"
    assert len(s.changes) == 1


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "target",
        "source",
        "recovery",
        "exclusion",
        "expiry",
        "settings",
        "pending",
        "source_order",
    ],
)
async def test_stale_or_unsafe_approval_never_writes(setup, change, monkeypatch):
    s = setup
    if change == "source_order":
        s.records = (A, "4.2.2.1")
        s.bad.add("4.2.2.1")
    form = await s.flow.async_step_apply_once()
    assert form["step_id"] == "confirm"
    if change == "target":
        s.bad.add(B)
    if change == "source":
        s.records = ()
    if change == "source_order":
        s.records = s.records[::-1]
    if change == "recovery":
        s.bad.clear()
    if change == "exclusion":
        s.excluded = {"4.2.2.2"}
    if change == "expiry":
        monkeypatch.setattr(config_flow, "monotonic", lambda: float("inf"))
    if change == "settings":
        object.__setattr__(s.entry, "options", MappingProxyType({"path": "/different"}))
    if change == "pending":
        await integration.router_guard(s.hass, s.entry.data["router"]).begin(
            "other.example.org", [B], [C]
        )
    result = await s.flow.async_step_confirm({"confirm": True})
    assert result["type"] == "abort" or result["step_id"] == "result"
    if change == "target":
        assert C in str(result["description_placeholders"])
    if change == "recovery":
        assert "замена не нужна" in str(result["description_placeholders"]).lower()
    await s.flow.async_step_confirm({"confirm": True})
    assert not s.saved and not s.changes


@pytest.mark.asyncio
async def test_auto_only_offers_read_only_check(setup):
    s = setup
    object.__setattr__(s.entry, "options", MappingProxyType({"apply": True}))
    assert "apply_once" not in (await s.flow.async_step_init())["menu_options"]
    assert (await s.flow.async_step_apply_once())["type"] == "abort"
    assert not s.changes


@pytest.mark.asyncio
async def test_real_auto_preview_is_read_only(setup):
    s = setup
    object.__setattr__(s.entry, "options", MappingProxyType({"apply": True}))
    coordinator = integration.DNSCoordinator(s.hass, s.entry)
    s.entry.runtime_data = coordinator
    form = await s.flow.async_step_inspect()
    assert (
        form["step_id"] == "result" and form["description_placeholders"]["target"] == B
    )
    assert not s.changes and not s.saved and not coordinator.guard.path.exists()
    await coordinator.async_shutdown()


@pytest.mark.asyncio
async def test_dns_failure_refuses_confirmation_with_guidance(setup, monkeypatch):
    monkeypatch.setattr(
        monitor, "router_dns", AsyncMock(side_effect=[setup.excluded, TimeoutError()])
    )
    result = await setup.flow.async_step_apply_once()
    assert result["step_id"] == "result" and not setup.changes
    assert "DNS" in result["description_placeholders"]["action"]


@pytest.mark.asyncio
async def test_confirmation_after_drift_publishes_new_proposal(setup):
    await setup.flow.async_step_apply_once()
    setup.bad.add(B)
    await setup.flow.async_step_confirm({"confirm": True})
    assert setup.entry.runtime_data.data["candidate_ips"] == [C]
    assert not setup.changes


@pytest.mark.asyncio
async def test_settings_persist_but_preview_does_not_change_them(setup):
    flow = setup.flow
    settings = await flow.async_step_settings()
    values = settings["data_schema"]({"notify": True, "notify_after": 3})
    result = await flow.async_step_settings(values)
    assert result["data"]["notify_after"] == 3 and not result["data"]["apply"]
    assert "password" not in result["data"]
    await flow.async_step_inspect()
    result = await flow.async_step_result({})
    assert result["data"] == setup.entry.options and not setup.changes


@pytest.mark.asyncio
async def test_automatic_button_label_and_unique_id(setup):
    from custom_components.netcraze_dns.button import DNSButtonEntity

    s = setup
    first = DNSButtonEntity(s.entry)
    object.__setattr__(s.entry, "options", MappingProxyType({"apply": True}))
    coordinator = integration.DNSCoordinator(s.hass, s.entry)
    s.entry.runtime_data = coordinator
    second = DNSButtonEntity(s.entry)
    assert first.unique_id == second.unique_id
    assert (
        "автозапись" in second.name.lower() and "автозапись" not in first.name.lower()
    )
    await coordinator.async_shutdown()


def test_translation_keys_and_placeholders():
    import json
    from pathlib import Path
    from string import Formatter

    root = Path(config_flow.__file__).parent
    strings = json.loads((root / "strings.json").read_text())
    assert json.loads((root / "translations/en.json").read_text()) == strings

    def fields(tree):
        if isinstance(tree, str):
            return sorted(name for _, name, _, _ in Formatter().parse(tree) if name)
        return {key: fields(val) for key, val in tree.items()}

    assert fields(json.loads((root / "translations/ru.json").read_text())) == fields(
        strings
    )
    options = strings["options"]["step"]
    assert set(options["init"]["menu_options"]) == {
        "settings",
        "apply_once",
        "inspect",
        "history",
        "reserve",
    }
    assert set(options["settings"]["data"]) == {str(k) for k in config_flow.fields({})}
    assert {"confirm", "result"} <= options.keys()


@pytest.mark.asyncio
async def test_ha_options_manager_confirmation_and_close(setup, monkeypatch):
    """Let Core perform step dispatch and schema validation."""
    manager = setup.hass.config_entries.options
    monkeypatch.setattr(
        type(manager),
        "async_create_flow",
        AsyncMock(return_value=config_flow.DNSOptions()),
    )
    menu = await manager.async_init(setup.entry.entry_id)
    flow_id = menu["flow_id"]
    preview = await manager.async_configure(flow_id, {"next_step_id": "apply_once"})
    assert preview["step_id"] == "confirm" and not setup.changes
    result = await manager.async_configure(flow_id, {"confirm": True})
    assert (
        result["step_id"] == "result" and result["description_placeholders"]["dns"] == B
    )
    assert result["description_placeholders"]["status"] == "updated"
    closed = await manager.async_configure(flow_id, {})
    assert closed["type"] == "create_entry" and not setup.entry.options
    assert setup.saved == [(B,)] and setup.entry.data["apply"] is False


@pytest.mark.asyncio
async def test_reauth_entry(setup, monkeypatch):
    from custom_components.netcraze_dns.router import LoginError

    s = setup
    f = config_flow.NetcrazeFlow()
    f.hass = s.hass
    f.context = {"source": "reauth", "entry_id": s.entry.entry_id}
    before = dict(s.entry.data)
    reload = AsyncMock()
    monkeypatch.setattr(config_entries.ConfigEntries, "async_reload", reload)
    form = await f.async_step_reauth(before)
    assert form["step_id"] == "reauth_confirm" and "private-secret" not in str(form)
    credentials = {"username": "replacement", "password": "new-secret"}
    for exc, reason in [(LoginError, "invalid_auth"), (TimeoutError, "cannot_connect")]:
        Router.login.side_effect = exc
        form = await f.async_step_reauth_confirm(credentials)
        assert form["errors"]["base"] == reason and "new-secret" not in str(form)
        assert s.entry.data == before
    Router.login.side_effect = None
    result = await f.async_step_reauth_confirm(credentials)
    assert result["reason"] == "reauth_successful"
    assert s.entry.data == before | credentials and s.entry.unique_id == "fixture"
    await s.hass.async_block_till_done()
    reload.assert_awaited_once_with(s.entry.entry_id)
    assert not s.changes


@pytest.mark.asyncio
async def test_poll_requests_reauth_only_for_bad_login(setup, monkeypatch):
    from unittest.mock import Mock

    from custom_components.netcraze_dns.router import LoginError

    start = Mock()
    monkeypatch.setattr(config_entries.ConfigEntry, "async_start_reauth", start)
    coordinator = setup.entry.runtime_data
    Router.login.side_effect = TimeoutError
    assert (await coordinator.poll())["status"] == "check_failed"
    start.assert_not_called()
    Router.login.side_effect = LoginError
    assert (await coordinator.poll())["status"] == "invalid_auth"
    start.assert_called_once_with(setup.hass)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "discover,ips,source",
    [(True, "", "public"), (True, B, "mixed"), (False, B, "manual")],
)
async def test_existing_source_roundtrip(setup, discover, ips, source):
    schema = config_flow.vol.Schema(
        config_flow.fields({"discover": discover, "candidates": ips})
    )
    values = schema({})
    assert values["ip_source"] == source
    result = await setup.flow.async_step_settings(values)
    assert (
        result["data"]["discover"] == discover and result["data"]["candidates"] == ips
    )


@pytest.mark.asyncio
async def test_ha_reauth_deduplicated_and_cancelled(setup, monkeypatch):
    from custom_components.netcraze_dns.router import LoginError

    s = setup
    manager = s.hass.config_entries.flow
    f = config_flow.NetcrazeFlow()
    f.init_step = "reauth"
    create = AsyncMock(return_value=f)
    monkeypatch.setattr(type(manager), "async_create_flow", create)
    Router.login.side_effect = LoginError
    for _ in range(2):
        await s.entry.runtime_data.poll()
        await s.hass.async_block_till_done()
    create.assert_awaited_once()
    assert len(manager.async_progress()) == 1
    manager.async_abort(f.flow_id)
    assert s.entry.data["password"] == "private-secret"
    assert not s.changes


@pytest.mark.asyncio
async def test_reauth_validates_read_before_saving(setup, monkeypatch):
    f = config_flow.NetcrazeFlow()
    f.hass = setup.hass
    f.context = {"source": "reauth", "entry_id": setup.entry.entry_id}
    monkeypatch.setattr(Router, "current", AsyncMock(side_effect=TimeoutError))
    result = await f.async_step_reauth_confirm(
        {"username": "new", "password": "replacement"}
    )
    assert result["errors"]["base"] == "cannot_connect"
    assert setup.entry.data["password"] == "private-secret"


@pytest.mark.asyncio
async def test_reauth_preserves_sibling_options_and_journal(setup, monkeypatch):
    s = setup
    addr = s.entry.data["router"]
    guard = s.entry.runtime_data.guard
    await guard.begin(s.entry.title, (A,), (B,))
    journal = guard.path.read_bytes()
    other = config_entries.ConfigEntry(
        data=dict(
            s.entry.data,
            username="other",
            password="unchanged",
            hostname="second.example.org",
        ),
        discovery_keys=MappingProxyType({}),
        domain=integration.DOMAIN,
        version=1,
        minor_version=1,
        options={},
        source="user",
        subentries_data=None,
        title="second.example.org",
        unique_id="second",
    )
    s.hass.config_entries._entries[other.entry_id] = other
    reload = AsyncMock()
    monkeypatch.setattr(config_entries.ConfigEntries, "async_reload", reload)
    options = {"apply": True, "interval": 45}
    s.hass.config_entries.async_update_entry(s.entry, options=options)
    await s.hass.async_block_till_done()
    reload.reset_mock()
    f = config_flow.NetcrazeFlow()
    f.hass = s.hass
    f.context = {"source": "reauth", "entry_id": s.entry.entry_id}
    result = await f.async_step_reauth_confirm(
        {"username": "api", "password": "rotated"}
    )
    await s.hass.async_block_till_done()
    assert result["reason"] == "reauth_successful"
    assert s.entry.options == options and s.entry.data["password"] == "rotated"
    assert other.data["router"] == addr and other.data["password"] == "unchanged"
    assert guard.path.read_bytes() == journal and not s.changes
    reload.assert_awaited_once_with(s.entry.entry_id)


@pytest.mark.asyncio
async def test_change_source_requires_consistent_list(setup):
    flow = setup.flow
    form = await flow.async_step_settings()
    values = form["data_schema"]({"ip_source": "public"})
    invalid = await flow.async_step_settings(values)
    assert invalid["errors"] == {"base": "invalid_source"}
    values["candidates"] = ""
    result = await flow.async_step_settings(values)
    assert result["data"]["discover"] and not result["data"]["candidates"]
    assert not setup.changes


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "issue,expected",
    [
        ("ok", "ready"),
        ("asset", "failed"),
        ("skip", "ready"),
        ("excluded", "missing"),
        ("primary", "primary_failed"),
        ("empty", "records"),
        ("multiple", "records"),
        ("policy", "exclusion_error"),
        ("dns", "dns_error"),
        ("paused", "paused"),
        ("lost", "changed"),
    ],
)
async def test_reserve_read_only(setup, monkeypatch, issue, expected):
    s = setup
    co = s.entry.runtime_data
    s.bad.clear()
    if issue == "empty":
        s.records = ()
    if issue == "multiple":
        s.records = (A, B)
    if issue == "primary":
        s.bad.add(A)
    if issue == "skip":
        s.excluded = {B}
    if issue == "excluded":
        s.excluded = {B, C}
    if issue == "policy":
        s.excluded = set()
    if issue == "dns":
        monkeypatch.setattr(
            monitor, "router_dns", AsyncMock(side_effect=[s.excluded, TimeoutError()])
        )
    if issue == "paused":
        await co.guard.begin("other.example.org", (A,), (B,))
    if issue == "lost":
        monkeypatch.setattr(Router, "current", AsyncMock(side_effect=[(A,), (C,)]))
    old = co.data.copy()
    old_alert = co.notices.state.copy()
    calls = []
    original = monitor.probe

    async def probe(web, c, ip):
        assert co.guard.lock.locked()
        calls.append(ip)
        if issue == "asset" and ip == B:
            return monitor.Probe("asset", "http_status", 404)
        return await original(web, c, ip)

    monkeypatch.setattr(monitor, "probe", probe)
    monkeypatch.setattr(monitor, "discover", AsyncMock(side_effect=AssertionError))
    form = await s.flow.async_step_reserve()
    assert form["step_id"] == "reserve_result"
    info = form["description_placeholders"]
    assert (
        info["status"] == expected
        and info["time"]
        and "private-secret" not in str(info)
    )
    if issue == "asset":
        assert "404" in info["checks"] and "Файл" in info["checks"] and calls == [A, B]
    if issue == "ok":
        assert calls == [A, B]
    if issue == "skip":
        assert calls == [A, C]
    if issue == "primary":
        assert calls == [A, A]
    if issue in ("policy", "paused", "multiple", "empty"):
        assert not calls
    assert (
        not s.changes
        and not s.saved
        and co.data == old
        and co.notices.state == old_alert
    )
    assert co.guard.path.exists() == (issue == "paused")
    assert (await s.flow.async_step_reserve_result({}))["data"] == s.entry.options


@pytest.mark.asyncio
@pytest.mark.parametrize("values", [{"discover": True}, {"max_active": 2}])
async def test_reserve_not_for_public_or_multiple(setup, values):
    s = setup
    object.__setattr__(s.entry, "options", MappingProxyType(values))
    s.entry.runtime_data.settings.update(values)
    assert "reserve" not in (await s.flow.async_step_init())["menu_options"]
    assert (await s.flow.async_step_reserve())["type"] == "abort"


@pytest.mark.asyncio
async def test_reserve_lock_cancel_and_budget(setup, monkeypatch):
    s = setup
    s.bad.clear()
    co = s.entry.runtime_data
    async with co.guard.lock:
        assert (await s.flow.async_step_reserve())["description_placeholders"][
            "status"
        ] == "busy"
    started = asyncio.Event()

    async def wait(*args):
        started.set()
        await asyncio.Event().wait()

    monkeypatch.setattr(monitor, "probe", wait)
    task = asyncio.create_task(s.flow.async_step_reserve())
    await asyncio.wait_for(started.wait(), 1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert not co.guard.lock.locked()
    monkeypatch.setattr(integration, "RESERVE_TIMEOUT", 0.02)
    assert (await s.flow.async_step_reserve())["description_placeholders"][
        "status"
    ] == "timeout"
    assert not co.guard.lock.locked() and not s.changes and not s.saved


@pytest.mark.asyncio
async def test_reserve_with_auto_does_not_probe_in_background(setup, monkeypatch):
    s = setup
    s.bad.clear()
    object.__setattr__(s.entry, "options", MappingProxyType({"apply": True}))
    co = s.entry.runtime_data
    co.settings["apply"] = True
    calls = AsyncMock(return_value=monitor.Probe())
    monkeypatch.setattr(monitor, "probe", calls)
    await co.poll()
    assert calls.await_count == 1
    await s.flow.async_step_reserve()
    assert calls.await_count == 3 and not s.changes and not s.saved


@pytest.mark.asyncio
async def test_reserve_via_ha_manager(setup, monkeypatch):
    s = setup
    s.bad.clear()
    manager = s.hass.config_entries.options
    monkeypatch.setattr(
        type(manager),
        "async_create_flow",
        AsyncMock(return_value=config_flow.DNSOptions()),
    )
    menu = await manager.async_init(s.entry.entry_id)
    flow_id = menu["flow_id"]
    info = await manager.async_configure(flow_id, {"next_step_id": "reserve"})
    assert info["description_placeholders"]["status"] == "ready"
    assert (await manager.async_configure(flow_id, {}))["type"] == "create_entry"
    assert not s.entry.options and not s.changes and not s.saved


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "issue,expected",
    [
        ("dns", "dns_mismatch"),
        ("private", "protected"),
        ("router", "router_error"),
        ("journal", "journal_error"),
    ],
)
async def test_reserve_refuses_unsafe_checks(setup, monkeypatch, issue, expected):
    from homeassistant.exceptions import HomeAssistantError

    s = setup
    s.bad.clear()
    co = s.entry.runtime_data
    probe = AsyncMock(return_value=monitor.Probe())
    monkeypatch.setattr(monitor, "probe", probe)
    if issue == "dns":
        monkeypatch.setattr(monitor, "router_dns", AsyncMock(return_value={C}))
    elif issue == "private":
        s.records = ("10.0.0.13",)
    elif issue == "router":
        monkeypatch.setattr(
            Router, "current", AsyncMock(side_effect=monitor.RouterError)
        )
    else:
        monkeypatch.setattr(co.guard, "load", AsyncMock(side_effect=HomeAssistantError))
    result = await co.reserve()
    assert result["status"] == expected
    assert probe.await_count == (1 if issue == "dns" else 0)
    assert not s.saved and not s.changes


@pytest.mark.asyncio
async def test_reserve_holds_shared_router_lock(setup, monkeypatch):
    s = setup
    s.bad.clear()
    co = s.entry.runtime_data
    other = config_entries.ConfigEntry(
        data=dict(s.entry.data, hostname="sibling.example.org"),
        discovery_keys=MappingProxyType({}),
        domain=integration.DOMAIN,
        version=1,
        minor_version=1,
        state=config_entries.ConfigEntryState.SETUP_IN_PROGRESS,
        options={},
        source="user",
        subentries_data=None,
        title="sibling.example.org",
        unique_id="sibling",
    )
    sibling = integration.DNSCoordinator(s.hass, other)
    reached = asyncio.Event()
    release = asyncio.Event()

    async def probe(web, c, ip):
        if ip == B:
            reached.set()
            await release.wait()
        return monitor.Probe()

    monkeypatch.setattr(monitor, "probe", probe)
    task = asyncio.create_task(co.reserve())
    await asyncio.wait_for(reached.wait(), 1)
    assert (await sibling.reserve())["status"] == "busy"
    poll = asyncio.create_task(sibling.poll())
    await asyncio.sleep(0)
    assert not poll.done()
    release.set()
    assert (await task)["status"] == "ready"
    assert (await asyncio.wait_for(poll, 1))["status"] == "healthy"
    await sibling.async_shutdown()
    assert not s.changes and not s.saved


@pytest.mark.asyncio
async def test_reserve_never_authorizes_stale_replacement(setup):
    s = setup
    s.bad.clear()
    assert (await s.entry.runtime_data.reserve())["status"] == "ready"
    s.bad.update([A, B])
    result = await s.flow.async_step_apply_once()
    assert result["description_placeholders"]["target"] == C
    assert not s.saved and not s.changes


@pytest.mark.parametrize("lang", ["ru", "en"])
def test_reserve_dialog_paragraphs(lang):
    import json
    from pathlib import Path

    path = Path(config_flow.__file__).parent / "translations" / f"{lang}.json"
    template = json.loads(path.read_text())["options"]["step"]["reserve_result"][
        "description"
    ]
    assert "\n\n{checks}\n\n{action}" in template


@pytest.mark.asyncio
async def test_history_empty_inspection_no_writes(setup, monkeypatch):
    s = setup
    before = s.entry.runtime_data.data.copy()
    login = AsyncMock(side_effect=AssertionError)
    monkeypatch.setattr(Router, "login", login)
    manager = s.hass.config_entries.options
    monkeypatch.setattr(
        type(manager),
        "async_create_flow",
        AsyncMock(return_value=config_flow.DNSOptions()),
    )
    menu = await manager.async_init(s.entry.entry_id)
    form = await manager.async_configure(menu["flow_id"], {"next_step_id": "history"})
    assert form["step_id"] == "history"
    assert "Нет сведений" in form["description_placeholders"]["history"]
    await manager.async_configure(menu["flow_id"], {})
    login.assert_not_called()
    assert not s.changes and not s.saved and before == s.entry.runtime_data.data


@pytest.mark.asyncio
async def test_history_once_notification_reload_and_privacy(setup):
    from custom_components.netcraze_dns.diagnostics import (
        async_get_config_entry_diagnostics,
    )
    from custom_components.netcraze_dns.sensor import DNSSensorEntity

    s = setup
    co = s.entry.runtime_data
    await s.flow.async_step_apply_once()
    await s.flow.async_step_confirm({"confirm": True})
    data = co.data
    assert data["reason"] == "updated" and data["last_change_reason"] == "timeout"
    assert ".." not in data["notice_message"]
    assert "тайм-аут" in data["notice_message"] and "Разов" in data["notice_message"]
    assert all(item not in data["notice_message"] for item in (A, B, "private-secret"))
    assert "_operation" not in DNSSensorEntity(s.entry).extra_state_attributes
    assert A not in str(await async_get_config_entry_diagnostics(s.hass, s.entry))
    assert (await co.poll())["last_change_at"] == data["checked_at"]
    history = (await s.flow.async_step_history())["description_placeholders"]["history"]
    assert A in history and B in history and "тайм-аут" in history
    assert "Разов" in history and "private-secret" not in history
    assert history.count(data["checked_at"]) == 1
    assert s.saved == [(B,)]


@pytest.mark.asyncio
async def test_history_auto_rollback_repeats_and_recovers(setup, monkeypatch):
    s = setup
    co = s.entry.runtime_data
    object.__setattr__(s.entry, "options", MappingProxyType({"apply": True}))
    co.settings["apply"] = True

    async def replace(router, expected, target):
        router.recoverable = (target,)
        s.records = target
        return target

    monkeypatch.setattr(Router, "replace", replace)

    async def dns(ip, host):
        return s.excluded if host == "other.example.org" else {A}

    monkeypatch.setattr(monitor, "router_dns", dns)
    # Reloading a notification store or a history view must not cause another write.
    co.notices.state = {}
    one = await co.poll()
    assert one["status"] == "rolled_back" and one["rollback_count"] == 1
    await co.manual()
    two = await co.poll()
    assert two["rollback_count"] == 2 and two["notice"] == "problem"
    assert (
        "2" in two["notice_message"]
        and "DNS" in two["notice_message"]
        and A not in two["notice_message"]
    )
    assert "Откатов подряд" in two["next_action"]
    three = await co.poll()
    assert three["rollback_count"] == 3 and "notice" not in three
    text = (await s.flow.async_step_history())["description_placeholders"]["history"]
    assert "Авто" in text and "3" in text and "DNS" in text
    assert s.records == (A,) and not s.saved
    s.bad.clear()
    result = await co.poll()
    assert result["rollback_count"] == 0 and result["notice"] == "recovered"


@pytest.mark.asyncio
async def test_pending_journal_has_priority(setup):
    s = setup
    co = s.entry.runtime_data
    await co.guard.begin("other.example.org", (A,), (C,))
    info = (await s.flow.async_step_history())["description_placeholders"]
    assert "Исправления" in info["warning"] and "other.example.org" not in str(info)
    assert co.guard.pending and not s.saved


@pytest.mark.asyncio
async def test_store_failure_does_not_retry_or_undo(setup, monkeypatch):
    s = setup
    co = s.entry.runtime_data
    original = type(co.history.store).async_save

    async def fail(store, *args, **kwargs):
        if store is co.history.store:
            raise OSError("disk unavailable")
        return await original(store, *args, **kwargs)

    monkeypatch.setattr(type(co.history.store), "async_save", fail)
    await s.flow.async_step_apply_once()
    await s.flow.async_step_confirm({"confirm": True})
    assert s.saved == [(B,)] and co.data["status"] == "updated" and not co.guard.pending
    assert co.data["history_error"]
    assert (await s.flow.async_step_history())["description_placeholders"]["warning"]
    await co.poll()
    assert s.saved == [(B,)]
