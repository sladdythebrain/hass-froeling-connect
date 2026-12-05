"""Persistent notification history, imported as long-term statistics."""

from __future__ import annotations

import re
from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any, cast

from froeling.datamodels import NotificationOverview
from homeassistant.components.recorder.models import StatisticData, StatisticMetaData
from homeassistant.components.recorder.statistics import (
    async_add_external_statistics,
    valid_statistic_id,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers.storage import Store

from .const import DOMAIN, LOGGER

try:  # Home Assistant >= 2025.4
    from homeassistant.components.recorder.models import StatisticMeanType
except ImportError:  # pragma: no cover - older Home Assistant: no statistics
    StatisticMeanType = None  # type: ignore[assignment,misc]

# `unit_class` exists in StatisticMetaData since Home Assistant 2025.11.
_HAS_UNIT_CLASS = "unit_class" in getattr(StatisticMetaData, "__annotations__", {})

STORAGE_VERSION = 1
SAVE_DELAY = 10

KEY_CONNECTION_LOSSES = "connection_losses"
KEY_OTHER = "other"

_DESCRIPTION_RE = re.compile(
    r"(?:Beschreibung|Description):\s*(.*?)\s+(?:Datum|Date):", re.DOTALL
)


def to_utc(value: datetime) -> datetime:
    """Return an aware UTC datetime; naive datetimes are taken as UTC."""
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def storage_key(entry_id: str) -> str:
    """Return the storage key of the notification history of a config entry."""
    return f"{DOMAIN}.{entry_id}.notification_history"


def parse_description(body: str | None) -> str | None:
    """Return the description text of a notification body, or None."""
    if not body:
        return None
    match = _DESCRIPTION_RE.search(body)
    if match is None:
        return None
    text = " ".join(match.group(1).split())
    return text or None


def statistic_key(record: Mapping[str, Any]) -> str:
    """Return the statistic key of a history record.

    Errors without error id are connection losses (same rule as
    `is_connection_lost`).
    """
    error_id = record.get("error_id")
    if error_id is not None:
        return f"code_{error_id}"
    severity = record.get("type")
    if isinstance(severity, str) and severity.upper() == "ERROR":
        return KEY_CONNECTION_LOSSES
    return KEY_OTHER


def statistic_id(facility_id: int, key: str) -> str:
    """Return the external statistic id of a facility and statistic key."""
    return f"{DOMAIN}:{facility_id}_notifications_{key}"


def _hour_start(date: str) -> datetime:
    """Return the start of the UTC hour of an ISO date (naive is taken as UTC)."""
    return to_utc(datetime.fromisoformat(date)).replace(
        minute=0, second=0, microsecond=0
    )


def build_statistics(
    records: Iterable[Mapping[str, Any]],
) -> dict[str, list[StatisticData]]:
    """Return hourly statistics per statistic key.

    `state` is the number of notifications in that hour, `sum` the cumulative
    count. Only hours with notifications are included, sorted by start.
    """
    counts: dict[str, dict[datetime, int]] = {}
    for record in records:
        date = record.get("date")
        if not date:
            continue
        hours = counts.setdefault(statistic_key(record), {})
        start = _hour_start(date)
        hours[start] = hours.get(start, 0) + 1

    result: dict[str, list[StatisticData]] = {}
    for key, hours in counts.items():
        total = 0
        rows: list[StatisticData] = []
        for start in sorted(hours):
            total += hours[start]
            rows.append(StatisticData(start=start, state=hours[start], sum=total))
        result[key] = rows
    return result


def statistic_name(
    facility_name: str, key: str, descriptions: Mapping[str, str]
) -> str:
    """Return the display name of a statistic."""
    if key == KEY_CONNECTION_LOSSES:
        return f"{facility_name} connection losses"
    if key == KEY_OTHER:
        return f"{facility_name} other notifications"
    code = key.removeprefix("code_")
    name = f"{facility_name} notifications code {code}"
    if description := descriptions.get(code):
        name += f" – {description}"
    return name


class NotificationHistory:
    """Every notification ever seen, persisted across restarts.

    Entries are only added, never removed, so statistics built from it never
    shrink when the cloud drops old notifications.
    """

    def __init__(self, hass: HomeAssistant, entry_id: str) -> None:
        """Initialize the history."""
        self._store: Store[dict[str, Any]] = Store(
            hass, STORAGE_VERSION, storage_key(entry_id)
        )
        self.notifications: dict[str, dict[str, Any]] = {}
        self.descriptions: dict[str, str] = {}
        self.loaded = False
        # Set when the entry is unloaded: no more (delayed) saves afterwards, so
        # a late refresh cannot recreate the file after the entry was removed.
        self.closed = False

    async def async_load(self) -> None:
        """Load the history from storage."""
        data = await self._store.async_load() or {}
        self.notifications = dict(data.get("notifications", {}))
        self.descriptions = dict(data.get("descriptions", {}))
        self.loaded = True

    def merge(
        self, facility_id: int, notifications: Iterable[NotificationOverview]
    ) -> bool:
        """Add unseen notifications; return True if the history changed."""
        changed = False
        for n in notifications:
            if n.id is None or n.date is None:
                continue
            nid = str(n.id)
            if nid in self.notifications:
                continue
            self.notifications[nid] = {
                "date": to_utc(n.date).isoformat(),
                "facility_id": facility_id,
                "type": n.type,
                "error_id": n.error_id,
            }
            changed = True
        return changed

    def set_description(self, code: int, text: str | None) -> bool:
        """Remember the description of a code (a newer, different text replaces it)."""
        if not text or self.descriptions.get(str(code)) == text:
            return False
        self.descriptions[str(code)] = text
        return True

    def codes_without_description(self) -> set[int]:
        """Return the error codes in the history without known description."""
        return {
            record["error_id"]
            for record in self.notifications.values()
            if record.get("error_id") is not None
            and str(record["error_id"]) not in self.descriptions
        }

    def records_by_facility(self) -> dict[int, list[dict[str, Any]]]:
        """Return the history records grouped by facility."""
        result: dict[int, list[dict[str, Any]]] = {}
        for record in self.notifications.values():
            result.setdefault(record["facility_id"], []).append(record)
        return result

    def _data(self) -> dict[str, Any]:
        """Return the data to store."""
        return {
            "notifications": self.notifications,
            "descriptions": self.descriptions,
        }

    def async_save(self) -> None:
        """Schedule saving the history."""
        if self.closed:
            return
        self._store.async_delay_save(self._data, SAVE_DELAY)

    async def async_flush(self) -> None:
        """Write a pending save now and close the history (entry unload).

        Afterwards `async_save` does nothing.
        """
        if self.closed:
            return
        self.closed = True
        if self.loaded:
            await self._store.async_save(self._data())

    async def async_remove(self) -> None:
        """Remove the stored history."""
        await self._store.async_remove()


def async_import_statistics(
    hass: HomeAssistant,
    history: NotificationHistory,
    facility_names: Mapping[int, str],
) -> bool:
    """Import the full history as external statistics.

    Returns False if the recorder is not loaded (nothing imported).
    """
    if "recorder" not in hass.config.components:
        LOGGER.debug("Recorder not loaded, not importing notification statistics")
        return False
    if StatisticMeanType is None:
        LOGGER.debug("Home Assistant too old for notification statistics")
        return False
    for fid, records in history.records_by_facility().items():
        facility_name = facility_names.get(fid) or str(fid)
        for key, rows in build_statistics(records).items():
            stat_id = statistic_id(fid, key)
            if not valid_statistic_id(stat_id):
                LOGGER.debug("Skipping invalid statistic id %s", stat_id)
                continue
            metadata: dict[str, Any] = {
                "source": DOMAIN,
                "statistic_id": stat_id,
                "name": statistic_name(facility_name, key, history.descriptions),
                "has_sum": True,
                "mean_type": StatisticMeanType.NONE,
                "unit_of_measurement": None,
            }
            if _HAS_UNIT_CLASS:
                metadata["unit_class"] = None
            async_add_external_statistics(hass, cast(StatisticMetaData, metadata), rows)
    return True
