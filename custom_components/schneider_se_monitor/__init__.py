"""The Schneider SE-Monitor integration."""

from __future__ import annotations

import asyncio
import re
from contextlib import suppress
from dataclasses import dataclass

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import (
    Appliance,
    SEMonitorAuth,
    SEMonitorAuthError,
    SEMonitorClient,
    SEMonitorConnectionError,
    SEMonitorRealtime,
    Site,
)
from .const import (
    CONF_ENABLE_APPLIANCES,
    CONF_ENABLE_REALTIME,
    CONF_REFRESH_TOKEN,
    CONF_SITE_ID,
    DOMAIN,
)
from .coordinator import SEMonitorEnergyCoordinator, SEMonitorRealtimeCoordinator

PLATFORMS: list[Platform] = [Platform.BINARY_SENSOR, Platform.SENSOR]

_APPLIANCE_ENTITY_UNIQUE_ID = re.compile(
    r"(?P<site_id>[0-9]+)_(?P<appliance_id>[0-9]+)_(?P<suffix>power|energy_today|on)"
)
_APPLIANCE_DEVICE_IDENTIFIER = re.compile(
    r"(?P<site_id>[0-9]+)_(?P<appliance_id>[0-9]+)"
)


@dataclass
class SEMonitorData:
    """Runtime data for a config entry."""

    site: Site
    appliances: list[Appliance]
    client: SEMonitorClient
    realtime: SEMonitorRealtimeCoordinator | None
    energy: SEMonitorEnergyCoordinator


type SEMonitorConfigEntry = ConfigEntry[SEMonitorData]


@callback
def _remove_appliance_registry_entries(
    hass: HomeAssistant, entry: SEMonitorConfigEntry
) -> None:
    """Remove this entry's detected appliance entities and unreferenced devices."""
    site_id = str(entry.data[CONF_SITE_ID])
    entity_registry = er.async_get(hass)
    device_registry = dr.async_get(hass)
    appliance_devices = [
        device
        for device in dr.async_entries_for_config_entry(
            device_registry, entry.entry_id
        )
        if any(
            identifier_domain == DOMAIN
            and (match := _APPLIANCE_DEVICE_IDENTIFIER.fullmatch(identifier))
            and match.group("site_id") == site_id
            for identifier_domain, identifier in device.identifiers
        )
    ]

    for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        match = _APPLIANCE_ENTITY_UNIQUE_ID.fullmatch(entity.unique_id)
        if (
            entity.platform == DOMAIN
            and entity.domain in {"sensor", "binary_sensor"}
            and match is not None
            and match.group("site_id") == site_id
            and (
                (
                    entity.domain == "sensor"
                    and match.group("suffix") in {"power", "energy_today"}
                )
                or (
                    entity.domain == "binary_sensor"
                    and match.group("suffix") == "on"
                )
            )
        ):
            entity_registry.async_remove(entity.entity_id)

    for device in appliance_devices:
        if device.config_entry_id != entry.entry_id:
            continue
        if er.async_entries_for_device(
            entity_registry, device.id, include_disabled_entities=True
        ):
            continue
        device_registry.async_remove_device(device.id)


@callback
def _remove_realtime_registry_entries(
    hass: HomeAssistant, entry: SEMonitorConfigEntry
) -> None:
    """Remove this entry's site-level realtime sensors from the entity registry."""
    site_id = str(entry.data[CONF_SITE_ID])
    realtime_unique_ids = {
        f"{site_id}_power",
        f"{site_id}_solar_power",
    }
    entity_registry = er.async_get(hass)
    for entity in er.async_entries_for_config_entry(entity_registry, entry.entry_id):
        if (
            entity.platform == DOMAIN
            and entity.domain == "sensor"
            and entity.unique_id in realtime_unique_ids
        ):
            entity_registry.async_remove(entity.entity_id)


async def async_setup_entry(hass: HomeAssistant, entry: SEMonitorConfigEntry) -> bool:
    """Set up SE-Monitor from a config entry."""
    session = async_get_clientsession(hass)
    auth = SEMonitorAuth(session, entry.data[CONF_REFRESH_TOKEN])
    client = SEMonitorClient(session, auth)
    site_id = entry.data[CONF_SITE_ID]
    enable_realtime = entry.options.get(CONF_ENABLE_REALTIME, True)
    enable_appliances = entry.options.get(CONF_ENABLE_APPLIANCES, True)

    try:
        site = await client.async_get_site(site_id)
        appliances = (
            [a for a in await client.async_get_appliances(site_id) if a.is_device]
            if enable_appliances
            else []
        )
    except SEMonitorAuthError as err:
        raise ConfigEntryAuthFailed(str(err)) from err
    except SEMonitorConnectionError as err:
        raise ConfigEntryNotReady(str(err)) from err

    @callback
    def _persist_refresh_token() -> None:
        """Save the refresh token if Cognito ever rotates it."""
        if auth.refresh_token != entry.data[CONF_REFRESH_TOKEN]:
            hass.config_entries.async_update_entry(
                entry, data={**entry.data, CONF_REFRESH_TOKEN: auth.refresh_token}
            )

    realtime_coordinator: SEMonitorRealtimeCoordinator | None = None
    ws: SEMonitorRealtime | None = None
    if enable_realtime:
        @callback
        def _on_auth_error(err: SEMonitorAuthError) -> None:
            assert realtime_coordinator is not None
            realtime_coordinator.auth_failed = err

        ws = SEMonitorRealtime(
            session, auth, site_id, on_data=lambda _d: None, on_auth_error=_on_auth_error
        )
        realtime_coordinator = SEMonitorRealtimeCoordinator(hass, entry, ws)

    energy_coordinator = SEMonitorEnergyCoordinator(
        hass,
        entry,
        client,
        site,
        {a.appliance_id for a in appliances},
        appliances_enabled=enable_appliances,
    )

    await energy_coordinator.async_config_entry_first_refresh()
    _persist_refresh_token()

    entry.runtime_data = SEMonitorData(
        site, appliances, client, realtime_coordinator, energy_coordinator
    )

    entry.async_on_unload(energy_coordinator.async_add_listener(_persist_refresh_token))
    if ws is not None and realtime_coordinator is not None:
        entry.async_create_background_task(
            hass, ws.run(), f"se_monitor_ws_{site_id}"
        )
        # The first realtime frame usually arrives within a few seconds; wait briefly so
        # the power sensor starts with a value, but never block setup on it.
        with suppress(TimeoutError):
            async with asyncio.timeout(20):
                await ws.first_data.wait()
        await realtime_coordinator.async_refresh()

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    if not enable_appliances:
        _remove_appliance_registry_entries(hass, entry)
    if not enable_realtime:
        _remove_realtime_registry_entries(hass, entry)

    options = dict(entry.options)

    async def _async_update_listener(
        hass: HomeAssistant, updated_entry: SEMonitorConfigEntry
    ) -> None:
        """Reload the entry when options change."""
        nonlocal options
        updated_options = dict(updated_entry.options)
        if options == updated_options:
            return
        options = updated_options
        await hass.config_entries.async_reload(updated_entry.entry_id)

    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True


async def async_unload_entry(hass: HomeAssistant, entry: SEMonitorConfigEntry) -> bool:
    """Unload a config entry (background websocket task is cancelled automatically)."""
    return await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
