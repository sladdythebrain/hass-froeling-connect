"""The Fröling Connect integration."""

from __future__ import annotations

from homeassistant.core import HomeAssistant

from .ash_box import AshBoxTracker
from .const import PLATFORMS
from .coordinator import (
    FroelingConnectConfigEntry,
    FroelingConnectDataUpdateCoordinator,
)
from .notification_history import NotificationHistory


async def async_setup_entry(
    hass: HomeAssistant, entry: FroelingConnectConfigEntry
) -> bool:
    """Set up Fröling Connect from a config entry."""

    coordinator = FroelingConnectDataUpdateCoordinator(hass, entry.entry_id)
    await coordinator.async_setup()

    entry.runtime_data = coordinator

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    return True


async def async_unload_entry(
    hass: HomeAssistant, entry: FroelingConnectConfigEntry
) -> bool:
    """Unload a config entry."""

    unloaded = await hass.config_entries.async_unload_platforms(entry, PLATFORMS)
    if unloaded:
        # Write a pending delayed save now, so it cannot recreate the history
        # file after async_remove_entry deleted it.
        await entry.runtime_data.notifications.history.async_flush()
        await entry.runtime_data.ash_box.async_close()
    return unloaded


async def async_remove_entry(
    hass: HomeAssistant, entry: FroelingConnectConfigEntry
) -> None:
    """Remove the stored notification history and ash box state (statistics are kept)."""
    await NotificationHistory(hass, entry.entry_id).async_remove()
    await AshBoxTracker.async_remove_store(hass, entry.entry_id)
