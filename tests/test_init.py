"""Config flow and setup tests."""
import asyncio
import datetime as dt
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant import config_entries
from homeassistant.core import HomeAssistant
from homeassistant.data_entry_flow import FlowResultType
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.schneider_se_monitor import api
from custom_components.schneider_se_monitor.const import (
    CONF_ENABLE_APPLIANCES,
    CONF_ENABLE_REALTIME,
    DOMAIN,
)

from .conftest import APPLIANCES, SITE, make_jwt

P = "custom_components.schneider_se_monitor"


async def _start(hass):
    result = await hass.config_entries.flow.async_init(DOMAIN, context={"source": config_entries.SOURCE_USER})
    assert result["type"] is FlowResultType.FORM
    url = result["description_placeholders"]["login_url"]
    state = dict(x.split("=", 1) for x in url.split("?", 1)[1].split("&"))["state"]
    return result, state


async def test_user_flow(hass: HomeAssistant):
    result, state = await _start(hass)
    with patch(f"{P}.config_flow.exchange_code", AsyncMock(return_value={"refresh_token": "rt", "id_token": make_jwt()})), \
         patch(f"{P}.config_flow.SEMonitorClient.async_get_sites", AsyncMock(return_value=[api._site(SITE)])), \
         patch(f"{P}.async_setup_entry", AsyncMock(return_value=True)):
        result = await hass.config_entries.flow.async_configure(
            result["flow_id"], {"redirect_url": f"http://localhost/?code=c&state={state}"})
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert result["title"] == "Test Home"
    assert result["data"] == {"refresh_token": "rt", "site_id": 12345}


async def test_user_flow_errors(hass: HomeAssistant):
    result, state = await _start(hass)
    result = await hass.config_entries.flow.async_configure(result["flow_id"], {"redirect_url": "nonsense"})
    assert result["errors"] == {"base": "invalid_url"}
    result = await hass.config_entries.flow.async_configure(
        result["flow_id"], {"redirect_url": "http://localhost/?code=c&state=bad"})
    assert result["errors"] == {"base": "invalid_auth"}
    # a fresh login link is issued after a failed attempt
    assert state not in result["description_placeholders"]["login_url"]


async def test_setup_creates_sensors(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data={"refresh_token": "rt", "site_id": 12345})
    entry.add_to_hass(hass)
    usage = api.EnergyUsage("2026-11-24", 12.5, 12.5, 0.0, 12.5, {101: 1.25})
    appliances = [api.Appliance.from_api(a) for a in APPLIANCES]
    month = api.EnergyUsage("2026-11-01", 300.0, 300.0, 0.0, 300.0, {})

    async def fake_run(self):
        self.last_data = api.RealtimeData.from_payload({"epoch": 1, "consumption": 693.8, "devices": [
            {"appliance_id": 101, "w": 150.5}, {"appliance_id": 102, "w": None}]})
        self.first_data.set()

    with patch(f"{P}.SEMonitorClient.async_get_site", AsyncMock(return_value=api._site(SITE))), \
         patch(f"{P}.SEMonitorClient.async_get_appliances", AsyncMock(return_value=appliances)), \
         patch(f"{P}.coordinator.SEMonitorClient.async_get_energy_usage", AsyncMock(side_effect=[[usage], [month]])), \
         patch(f"{P}.SEMonitorRealtime.run", fake_run), \
         patch(f"{P}.coordinator.datetime") as dt:
        import datetime as _d
        dt.now.return_value = _d.datetime(2026, 11, 24, 12, 0)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        await entry.runtime_data.realtime.async_refresh()
        await hass.async_block_till_done()

    assert hass.states.get("sensor.test_home_energy_today").state == "12.5"
    assert hass.states.get("sensor.test_home_energy_this_month").state == "300.0"
    assert hass.states.get("sensor.test_home_power").state == "693.8"
    assert hass.states.get("sensor.test_home_solar_power") is None

    # per-device entities (the "mains" pseudo device is skipped)
    assert hass.states.get("sensor.fridge_power").state == "150.5"
    assert hass.states.get("binary_sensor.fridge").state == "on"
    assert hass.states.get("sensor.fridge_energy_today").state == "1.25"
    assert hass.states.get("sensor.washer_power").state == "0.0"
    assert hass.states.get("binary_sensor.washer").state == "off"
    assert hass.states.get("sensor.washer_energy_today").state == "0.0"
    assert hass.states.get("sensor.always_on_power").state == "unknown"  # not in live frame
    assert hass.states.get("sensor.mains_power") is None


async def test_setup_auth_failure_starts_reauth(hass: HomeAssistant):
    entry = MockConfigEntry(domain=DOMAIN, unique_id="12345", data={"refresh_token": "rt", "site_id": 12345})
    entry.add_to_hass(hass)
    with patch(f"{P}.SEMonitorClient.async_get_site", AsyncMock(side_effect=api.SEMonitorAuthError("expired"))):
        assert not await hass.config_entries.async_setup(entry.entry_id)
    flows = hass.config_entries.flow.async_progress()
    assert flows and flows[0]["context"]["source"] == "reauth"


async def test_failed_disabled_setup_preserves_appliance_registry(hass: HomeAssistant):
    """Do not clean appliance registry entries until disabled setup succeeds."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        data={"refresh_token": "rt", "site_id": 12345},
        options={
            CONF_ENABLE_REALTIME: False,
            CONF_ENABLE_APPLIANCES: False,
        },
    )
    entry.add_to_hass(hass)
    device_registry = dr.async_get(hass)
    entity_registry = er.async_get(hass)
    device = device_registry.async_get_or_create(
        config_entry_id=entry.entry_id,
        identifiers={(DOMAIN, "12345_101")},
        name="Fridge",
    )
    entity = entity_registry.async_get_or_create(
        "sensor",
        DOMAIN,
        "12345_101_power",
        config_entry=entry,
        device_id=device.id,
    )

    with patch(
        f"{P}.SEMonitorClient.async_get_site",
        AsyncMock(side_effect=api.SEMonitorConnectionError("offline")),
    ):
        assert not await hass.config_entries.async_setup(entry.entry_id)

    assert entity_registry.async_get(entity.entity_id) is entity
    assert device_registry.async_get(device.id) is device


@pytest.mark.parametrize(
    ("enable_realtime", "enable_appliances"),
    [(False, False), (True, False), (False, True)],
)
async def test_setup_option_combinations(
    hass: HomeAssistant, enable_realtime: bool, enable_appliances: bool
):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        data={"refresh_token": "rt", "site_id": 12345},
        options={
            CONF_ENABLE_REALTIME: enable_realtime,
            CONF_ENABLE_APPLIANCES: enable_appliances,
        },
    )
    entry.add_to_hass(hass)
    usage = api.EnergyUsage("2026-11-24", 12.5, 12.5, 0.0, 12.5, {101: 1.25})
    month = api.EnergyUsage("2026-11-01", 300.0, 300.0, 0.0, 300.0, {})
    appliances = [api.Appliance.from_api(a) for a in APPLIANCES]
    realtime_data = api.RealtimeData.from_payload(
        {"epoch": 1, "consumption": 693.8, "devices": [{"appliance_id": 101, "w": 150.5}]}
    )

    run_calls = []

    async def fake_run(realtime):
        run_calls.append(realtime)
        realtime.last_data = realtime_data
        realtime.first_data.set()

    with patch(
        f"{P}.SEMonitorClient.async_get_site", AsyncMock(return_value=api._site(SITE))
    ), patch(
        f"{P}.SEMonitorClient.async_get_appliances",
        AsyncMock(return_value=appliances),
    ) as get_appliances, patch(
        f"{P}.coordinator.SEMonitorClient.async_get_energy_usage",
        AsyncMock(side_effect=[[usage], [month]]),
    ) as get_energy, patch(
        f"{P}.SEMonitorRealtime.run", fake_run
    ), patch(f"{P}.coordinator.datetime") as coordinator_datetime:
        coordinator_datetime.now.return_value = dt.datetime(2026, 11, 24, 12, 0)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

    assert get_appliances.await_count == int(enable_appliances)
    assert get_energy.await_count == 2
    assert len(run_calls) == int(enable_realtime)
    assert (entry.runtime_data.realtime is not None) is enable_realtime
    assert hass.states.get("sensor.test_home_energy_today").state == "12.5"
    assert (hass.states.get("sensor.test_home_power") is not None) is enable_realtime
    assert (hass.states.get("sensor.fridge_energy_today") is not None) is enable_appliances
    assert (
        hass.states.get("sensor.fridge_power") is not None
    ) is (enable_realtime and enable_appliances)
    assert (
        hass.states.get("binary_sensor.fridge") is not None
    ) is (enable_realtime and enable_appliances)


async def test_realtime_option_cleanup_and_reenable(hass: HomeAssistant):
    """Remove only site realtime entities while disabled and restore them on re-enable."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    from custom_components.schneider_se_monitor.coordinator import (
        SEMonitorRealtimeCoordinator,
    )

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        data={"refresh_token": "rt", "site_id": 12345},
        options={
            CONF_ENABLE_REALTIME: True,
            CONF_ENABLE_APPLIANCES: True,
        },
    )
    entry.add_to_hass(hass)
    site = api._site({**SITE, "has_solar": True})
    usage = api.EnergyUsage("2026-11-24", 12.5, 12.5, 0.0, 12.5, {101: 1.25})
    month = api.EnergyUsage("2026-11-01", 300.0, 300.0, 0.0, 300.0, {})
    appliances = [api.Appliance.from_api(a) for a in APPLIANCES]
    run_calls = []
    stopped_events = []
    shutdown_calls = []
    original_shutdown = SEMonitorRealtimeCoordinator.async_shutdown

    async def counting_shutdown(coordinator):
        shutdown_calls.append(coordinator)
        await original_shutdown(coordinator)

    async def fake_run(realtime):
        run_calls.append(realtime)
        stopped = asyncio.Event()
        stopped_events.append(stopped)
        realtime.last_data = api.RealtimeData.from_payload(
            {
                "epoch": len(run_calls),
                "consumption": 693.8,
                "devices": [{"appliance_id": 101, "w": 150.5}],
            }
        )
        realtime.first_data.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with (
        patch(
            f"{P}.SEMonitorClient.async_get_site",
            AsyncMock(return_value=site),
        ),
        patch(
            f"{P}.SEMonitorClient.async_get_appliances",
            AsyncMock(return_value=appliances),
        ),
        patch(
            f"{P}.coordinator.SEMonitorClient.async_get_energy_usage",
            AsyncMock(side_effect=[[usage], [month]] * 3),
        ),
        patch(
            f"{P}.coordinator.SEMonitorRealtimeCoordinator.async_shutdown",
            counting_shutdown,
        ),
        patch(f"{P}.SEMonitorRealtime.run", fake_run),
        patch(f"{P}.coordinator.datetime") as coordinator_datetime,
    ):
        coordinator_datetime.now.return_value = dt.datetime(2026, 11, 24, 12, 0)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()

        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        other_entry = MockConfigEntry(
            domain=DOMAIN,
            unique_id="77777",
            data={"refresh_token": "rt", "site_id": 77777},
        )
        other_entry.add_to_hass(hass)
        other_site_entity = entity_registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "77777_power",
            config_entry=other_entry,
        )
        initial_unique_ids = {
            entity.unique_id
            for entity in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        }
        untracked_site_entity = entity_registry.async_get_or_create(
            "sensor",
            DOMAIN,
            "99999_power",
            config_entry=entry,
        )
        realtime_unique_ids = {"12345_power", "12345_solar_power"}
        historical_unique_ids = {
            "12345_energy_today",
            "12345_import_today",
            "12345_export_today",
            "12345_energy_month",
            "12345_101_energy_today",
            "12345_102_energy_today",
            "12345_103_energy_today",
        }
        assert realtime_unique_ids.issubset(initial_unique_ids)
        assert historical_unique_ids.issubset(initial_unique_ids)
        main_device = device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345"), entry.entry_id
        )
        assert main_device is not None
        realtime_coordinator = entry.runtime_data.realtime
        assert realtime_coordinator is not None

        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_ENABLE_REALTIME: False,
                CONF_ENABLE_APPLIANCES: True,
            },
        )
        await hass.async_block_till_done()
        await stopped_events[0].wait()

        disabled_unique_ids = {
            entity.unique_id
            for entity in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        }
        assert not realtime_unique_ids.intersection(disabled_unique_ids)
        assert historical_unique_ids.issubset(disabled_unique_ids)
        assert "99999_power" in disabled_unique_ids
        assert entity_registry.async_get(other_site_entity.entity_id) is other_site_entity
        assert (
            entity_registry.async_get(untracked_site_entity.entity_id)
            is untracked_site_entity
        )
        assert {
            "12345_101_power",
            "12345_101_on",
        }.issubset(disabled_unique_ids)
        assert device_registry.async_get(main_device.id) is main_device
        assert realtime_coordinator._shutdown_requested
        assert shutdown_calls == [realtime_coordinator]
        assert len(run_calls) == 1

        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_ENABLE_REALTIME: True,
                CONF_ENABLE_APPLIANCES: True,
            },
        )
        await hass.async_block_till_done()
        reenabled_coordinator = entry.runtime_data.realtime
        assert reenabled_coordinator is not None
        assert reenabled_coordinator is not realtime_coordinator

        reenabled_unique_ids = {
            entity.unique_id
            for entity in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        }
        assert reenabled_unique_ids == initial_unique_ids | {"99999_power"}
        assert len(run_calls) == 2
        assert (
            len(
                [
                    entity
                    for entity in er.async_entries_for_config_entry(
                        entity_registry, entry.entry_id
                    )
                    if entity.unique_id == "12345_power"
                ]
            )
            == 1
        )

        assert await hass.config_entries.async_unload(entry.entry_id)
        await hass.async_block_till_done()
        await stopped_events[1].wait()
        assert shutdown_calls == [realtime_coordinator, reenabled_coordinator]


async def test_options_flow_stores_options_and_reloads(hass: HomeAssistant):
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        data={"refresh_token": "rt", "site_id": 12345},
        options={CONF_ENABLE_REALTIME: False, CONF_ENABLE_APPLIANCES: False},
    )
    entry.add_to_hass(hass)
    usage = api.EnergyUsage("2026-11-24", 12.5, 12.5, 0.0, 12.5, {})
    month = api.EnergyUsage("2026-11-01", 300.0, 300.0, 0.0, 300.0, {})
    with patch(
        f"{P}.SEMonitorClient.async_get_site", AsyncMock(return_value=api._site(SITE))
    ), patch(
        f"{P}.coordinator.SEMonitorClient.async_get_energy_usage",
        AsyncMock(side_effect=[[usage], [month]]),
    ), patch(
        f"{P}.SEMonitorClient.async_get_appliances", AsyncMock()
    ):
        assert await hass.config_entries.async_setup(entry.entry_id)

        with patch.object(
            hass.config_entries, "async_reload", AsyncMock(return_value=True)
        ) as reload_entry:
            entry.runtime_data.client.auth.refresh_token = "rotated"
            energy_data = entry.runtime_data.energy.data
            assert energy_data is not None
            entry.runtime_data.energy.async_set_updated_data(energy_data)
            await hass.async_block_till_done()
            reload_entry.assert_not_awaited()

            result = await hass.config_entries.options.async_init(entry.entry_id)
            assert result["type"] is FlowResultType.FORM
            result = await hass.config_entries.options.async_configure(
                result["flow_id"],
                {CONF_ENABLE_REALTIME: True, CONF_ENABLE_APPLIANCES: True},
            )
            assert result["type"] is FlowResultType.CREATE_ENTRY
            assert result["data"] == {
                CONF_ENABLE_REALTIME: True,
                CONF_ENABLE_APPLIANCES: True,
            }
            await hass.async_block_till_done()

        reload_entry.assert_awaited_once_with(entry.entry_id)
    assert entry.options == {
        CONF_ENABLE_REALTIME: True,
        CONF_ENABLE_APPLIANCES: True,
    }


async def test_appliance_registry_cleanup_and_reenable(hass: HomeAssistant):
    """Clean only appliance registry entries and retain stable IDs on re-enable."""
    from homeassistant.helpers import device_registry as dr
    from homeassistant.helpers import entity_registry as er

    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id="12345",
        data={"refresh_token": "rt", "site_id": 12345},
    )
    entry.add_to_hass(hass)
    unrelated_entry = MockConfigEntry(
        domain="unrelated_integration", unique_id="unrelated"
    )
    unrelated_entry.add_to_hass(hass)
    usage = api.EnergyUsage("2026-11-24", 12.5, 12.5, 0.0, 12.5, {101: 1.25})
    month = api.EnergyUsage("2026-11-01", 300.0, 300.0, 0.0, 300.0, {})
    appliances = [api.Appliance.from_api(a) for a in APPLIANCES]
    energy_responses = [[usage], [month]] * 5
    started = asyncio.Event()
    stopped = asyncio.Event()
    run_calls = []

    async def fake_run(realtime):
        run_calls.append(realtime)
        realtime.last_data = api.RealtimeData.from_payload(
            {"epoch": 1, "consumption": 693.8, "devices": [{"appliance_id": 101, "w": 150.5}]}
        )
        realtime.first_data.set()
        started.set()
        try:
            await asyncio.Event().wait()
        finally:
            stopped.set()

    with patch(
        f"{P}.SEMonitorClient.async_get_site", AsyncMock(return_value=api._site(SITE))
    ), patch(
        f"{P}.SEMonitorClient.async_get_appliances",
        AsyncMock(return_value=appliances),
    ) as get_appliances, patch(
        f"{P}.coordinator.SEMonitorClient.async_get_energy_usage",
        AsyncMock(side_effect=energy_responses),
    ) as get_energy, patch(
        f"{P}.SEMonitorRealtime.run", fake_run
    ), patch(f"{P}.coordinator.datetime") as coordinator_datetime:
        coordinator_datetime.now.return_value = dt.datetime(2026, 11, 24, 12, 0)
        assert await hass.config_entries.async_setup(entry.entry_id)
        await started.wait()
        assert len(run_calls) == 1

        entity_registry = er.async_get(hass)
        device_registry = dr.async_get(hass)
        original_entry_entities = {
            entity.unique_id
            for entity in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        }
        site_entity_ids = {
            "12345_energy_today",
            "12345_import_today",
            "12345_energy_month",
        }
        realtime_site_entity_ids = {"12345_power"}
        assert (site_entity_ids | realtime_site_entity_ids).issubset(
            original_entry_entities
        )
        appliance_entity_ids = (
            original_entry_entities - site_entity_ids - realtime_site_entity_ids
        )
        assert appliance_entity_ids

        fridge_device = device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345_101"), entry.entry_id
        )
        washer_device = device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345_102"), entry.entry_id
        )
        assert fridge_device is not None
        assert washer_device is not None

        unrelated_device = device_registry.async_get_or_create(
            config_entry_id=unrelated_entry.entry_id,
            identifiers={("unrelated_integration", "other_device")},
            name="Other device",
        )
        unrelated_entity = entity_registry.async_get_or_create(
            "sensor",
            "unrelated_integration",
            "foreign_appliance_entity",
            config_entry=unrelated_entry,
            device_id=washer_device.id,
        )

        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_ENABLE_REALTIME: False,
                CONF_ENABLE_APPLIANCES: True,
            },
        )
        await hass.async_block_till_done()
        await stopped.wait()

        assert hass.states.get("sensor.fridge_energy_today") is not None
        assert hass.states.get("sensor.fridge_power").attributes.get("restored")
        assert hass.states.get("binary_sensor.fridge").attributes.get("restored")
        assert device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345_101"), entry.entry_id
        ) is not None
        assert get_appliances.await_count == 2
        assert get_energy.await_count == 4
        assert len(run_calls) == 1

        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_ENABLE_REALTIME: False,
                CONF_ENABLE_APPLIANCES: False,
            },
        )
        await hass.async_block_till_done()

        current_entities = er.async_entries_for_config_entry(
            entity_registry, entry.entry_id
        )
        assert {entity.unique_id for entity in current_entities} == site_entity_ids
        assert entity_registry.async_get(unrelated_entity.entity_id) is unrelated_entity
        assert hass.states.get("sensor.test_home_energy_today").state == "12.5"
        assert device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345"), entry.entry_id
        ) is not None
        assert device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345_101"), entry.entry_id
        ) is None
        assert device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345_103"), entry.entry_id
        ) is None
        # Keep a device with an unrelated entity attached to it.
        assert device_registry.async_get_device_by_identifier(
            (DOMAIN, "12345_102"), entry.entry_id
        ) is not None
        assert device_registry.async_get(unrelated_device.id) is unrelated_device
        assert get_appliances.await_count == 2
        assert get_energy.await_count == 6
        assert len(run_calls) == 1

        # A second disabled setup repeats cleanup without errors or collateral removal.
        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_ENABLE_REALTIME: False,
                CONF_ENABLE_APPLIANCES: False,
            },
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        await hass.async_block_till_done()
        assert {
            entity.unique_id
            for entity in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        } == site_entity_ids
        assert entity_registry.async_get(unrelated_entity.entity_id) is unrelated_entity
        assert get_appliances.await_count == 2
        assert get_energy.await_count == 8
        assert len(run_calls) == 1

        assert await hass.config_entries.async_unload(entry.entry_id)
        hass.config_entries.async_update_entry(
            entry,
            options={
                CONF_ENABLE_REALTIME: True,
                CONF_ENABLE_APPLIANCES: True,
            },
        )
        assert await hass.config_entries.async_setup(entry.entry_id)
        assert get_appliances.await_count == 3
        assert len(run_calls) == 2
        reenabled_entities = {
            entity.unique_id
            for entity in er.async_entries_for_config_entry(
                entity_registry, entry.entry_id
            )
        }
        assert reenabled_entities == original_entry_entities
        assert hass.states.get("sensor.fridge_power") is not None
        assert hass.states.get("binary_sensor.fridge") is not None
        assert hass.states.get("sensor.fridge_energy_today") is not None
        for appliance_id in (101, 102, 103):
            assert len(
                device_registry.async_get_devices(
                    identifiers={(DOMAIN, f"12345_{appliance_id}")},
                    config_entry_id=entry.entry_id,
                )
            ) == 1

        stopped.clear()
        assert await hass.config_entries.async_unload(entry.entry_id)
        await stopped.wait()
