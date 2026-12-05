"""Button platform for Fröling Connect integration."""

from __future__ import annotations

from homeassistant.components.button import ButtonEntity
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from .ash_box import AshBoxEntity
from .const import LOGGER
from .coordinator import FroelingConnectConfigEntry

PARALLEL_UPDATES = 0


async def async_setup_entry(
    hass: HomeAssistant,
    entry: FroelingConnectConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Add the ash box buttons from a config_entry."""
    tracker = entry.runtime_data.ash_box
    async_add_entities(
        FroelingAshBoxEmptiedButton(tracker, fid) for fid in tracker.facility_ids
    )


class FroelingAshBoxEmptiedButton(AshBoxEntity, ButtonEntity):
    """Button to record that the ash box was emptied."""

    key = "emptied"

    async def async_press(self) -> None:
        """Record an emptying now."""
        try:
            accepted = await self.tracker.async_emptied(self._facility_id)
        except ValueError as e:
            raise HomeAssistantError(str(e)) from e
        if not accepted:
            LOGGER.info(
                "Ash box emptying ignored: already emptied within the last hours"
            )
