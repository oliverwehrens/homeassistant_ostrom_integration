"""The Ostrom integration."""
from __future__ import annotations

import logging
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError
from homeassistant.const import Platform

_LOGGER = logging.getLogger(__name__)
DOMAIN = "ostrom"
PLATFORMS = [Platform.SENSOR]

async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Ostrom from a config entry."""
    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))
    return True

async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when options change so new credentials take effect."""
    await hass.config_entries.async_reload(entry.entry_id)

async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        hass.data.get(DOMAIN, {}).pop(entry.entry_id, None)
    return unloaded

async def async_setup(hass: HomeAssistant, config: dict) -> bool:
    """Set up the Ostrom component."""
    _LOGGER.info("Setting up Ostrom integration")
    hass.states.async_set("ostrom.status", "running")
    hass.data.setdefault(DOMAIN, {})

    async def _rebuild_statistics(call: ServiceCall) -> None:
        """Delete and re-import the consumption and cost statistics."""
        coordinators = list(hass.data.get(DOMAIN, {}).values())
        if not coordinators:
            raise HomeAssistantError("Ostrom integration is not loaded")
        # The statistics are shared by all entries, so one rebuild is enough
        await coordinators[0].async_rebuild_statistics()

    hass.services.async_register(DOMAIN, "rebuild_statistics", _rebuild_statistics)
    return True 