from __future__ import annotations

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.helpers.aiohttp_client import async_get_clientsession

from .api import ToposyncApiError, ToposyncClient
from .const import (
    CONF_TOKEN,
    CONF_PUBLIC_URL,
    CONF_URL,
    DATA_AUTH_STATUS,
    DATA_CLIENT,
    DATA_FRONTEND_REGISTERED,
    DATA_MANIFEST_CACHE,
    DATA_VISUAL_STATE_COORDINATOR,
    DATA_PUBLIC_URL,
    DOMAIN,
)
from .frontend import async_setup_frontend, async_unload_frontend
from .manifest import ToposyncManifestCache
from .coordinator import ToposyncVisualStateCoordinator

PLATFORMS = [Platform.CAMERA, Platform.SENSOR, Platform.BINARY_SENSOR]


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    domain_data = hass.data.setdefault(DOMAIN, {})
    client = ToposyncClient(
        async_get_clientsession(hass),
        url=entry.data[CONF_URL],
        token=entry.data.get(CONF_TOKEN, ""),
    )
    try:
        auth_status = await client.get_auth_status()
    except ToposyncApiError as error:
        if error.status in {401, 403}:
            raise ConfigEntryAuthFailed("Toposync authentication failed") from error
        if error.status is None or error.status in {408, 429} or 500 <= error.status < 600:
            raise ConfigEntryNotReady("Toposync is temporarily unavailable") from error
        raise
    if auth_status.get("authenticated") is not True:
        raise ConfigEntryAuthFailed("Toposync authentication failed")
    manifest_cache = ToposyncManifestCache(client)
    await manifest_cache.refresh()
    visual_states = ToposyncVisualStateCoordinator(hass, entry, client)
    await visual_states.async_refresh()
    domain_data[entry.entry_id] = {
        DATA_CLIENT: client,
        DATA_MANIFEST_CACHE: manifest_cache,
        DATA_VISUAL_STATE_COORDINATOR: visual_states,
        DATA_AUTH_STATUS: auth_status,
        DATA_PUBLIC_URL: str(
            entry.data.get(CONF_PUBLIC_URL) or entry.data[CONF_URL]
        ).strip(),
    }
    if not domain_data.get(DATA_FRONTEND_REGISTERED):
        await async_setup_frontend(hass, entry)
        domain_data[DATA_FRONTEND_REGISTERED] = True
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    return True


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    unload_ok = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unload_ok:
        domain_data = hass.data.get(DOMAIN, {})
        data = domain_data.get(entry.entry_id, {})
        if manifest_cache := data.get(DATA_MANIFEST_CACHE):
            await manifest_cache.async_shutdown()
        if coordinator := data.get(DATA_VISUAL_STATE_COORDINATOR):
            await coordinator.async_shutdown()
        domain_data.pop(entry.entry_id, None)
        remaining_entries = [
            value
            for value in domain_data.values()
            if isinstance(value, dict) and DATA_CLIENT in value
        ]
        if not remaining_entries and domain_data.get(DATA_FRONTEND_REGISTERED):
            async_unload_frontend(hass)
            domain_data.pop(DATA_FRONTEND_REGISTERED, None)
    return unload_ok
