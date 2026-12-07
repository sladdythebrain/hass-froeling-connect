"""Tests for the ash box fill level and forecast (fork-only feature).

The tests drive the feature through Home Assistant only: entity states and
attributes, the button/number services, the stored state and the recorder
statistics of the operating-hours sensor. All data is synthetic.
"""

from __future__ import annotations

import asyncio
import importlib
from collections.abc import Generator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from froeling.datamodels.component import Component, Parameter
from homeassistant.components.recorder import Recorder
from homeassistant.components.recorder import statistics as recorder_statistics
from homeassistant.components.recorder.models import StatisticMeanType
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import (
    ATTR_FRIENDLY_NAME,
    ATTR_UNIT_OF_MEASUREMENT,
    STATE_UNAVAILABLE,
    STATE_UNKNOWN,
    EntityCategory,
)
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.util import dt as dt_util
from homeassistant.util.unit_conversion import DurationConverter
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.froeling_connect import ash_box as ab
from custom_components.froeling_connect import coordinator as coordinator_module
from custom_components.froeling_connect.const import DOMAIN

from .conftest import FACILITY_ID, FACILITY_NAME, setup_integration
from .test_notifications import refresh_notifications, set_notifications

NOW = datetime(2026, 12, 1, 12, 0, tzinfo=UTC)

COMPONENT_ID = "1_100"
COMPONENT_NAME = "Kessel"
PARAMETER_ID = "70_98"
OPERATION_HOURS_UNIQUE_ID = f"{FACILITY_ID}_{COMPONENT_ID}_{PARAMETER_ID}"
# generate_entity_id(f"{fid}_{component.display_name}_{parameter.name}")
OPERATION_HOURS_ENTITY = f"sensor.{FACILITY_ID}_kessel_operationhours"

DEFAULT_CAPACITY = 220.0
HOURS_PER_DAY = 9.0

ASH_BOX_PLATFORMS = {
    "emptied": "button",
    "fill_level": "sensor",
    "full_forecast": "sensor",
    "last_emptied": "sensor",
    "boiler_stop": "sensor",
    "capacity": "number",
}
ASH_BOX_NAMES = {
    "emptied": "Ash box emptied",
    "fill_level": "Ash box fill level",
    "full_forecast": "Ash box full (forecast)",
    "last_emptied": "Ash box last emptied",
    "boiler_stop": "Boiler stops at the latest",
    "capacity": "Operating hours per ash box filling",
}


# --- Helpers ---------------------------------------------------------------


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Prepare the recorder database before hass is created (see stats tests)."""


class OperationHours:
    """A real froeling Parameter 'operationHours' whose value tests change."""

    def __init__(self, value: float | None) -> None:
        """Create the component and its parameter."""
        session = MagicMock()
        self.parameter = Parameter(
            session,
            FACILITY_ID,
            PARAMETER_ID,
            "Betriebsstunden",
            "operationHours",
            False,
            "NumValueObject",
            "h",
            None,
            "0",
            "1000000",
            None,
        )
        self.set(value)
        component = Component(FACILITY_ID, COMPONENT_ID, session)
        component.display_name = COMPONENT_NAME
        component.display_category = "Kessel"
        component.standard_name = "boiler"
        component.type = "BOILER"
        component.sub_type = None
        component.update = AsyncMock(side_effect=lambda: {PARAMETER_ID: self.parameter})
        self.component = component

    def set(self, value: float | None) -> None:
        """Set the value as the API delivers it (a string)."""
        self.parameter.value = None if value is None else str(int(value))


@pytest.fixture
def operation_hours(mock_froeling: MagicMock) -> Generator[OperationHours]:
    """Give the mocked facility a boiler component with operating hours.

    The coordinator rate-limits component polls with asyncio.sleep(0.5); with a
    frozen clock (freezer) that sleep never ends, so it is skipped here.
    """
    hours = OperationHours(6000)
    facility = mock_froeling.get_facilities.return_value[0]
    facility.get_components = AsyncMock(return_value=[hours.component])

    async def _no_sleep(delay: float, result: Any = None) -> Any:
        return await real_sleep(0, result)

    real_sleep = asyncio.sleep
    fake_asyncio = SimpleNamespace(**vars(asyncio))
    fake_asyncio.sleep = _no_sleep
    with patch.object(coordinator_module, "asyncio", fake_asyncio):
        yield hours


def utc(*args: int) -> datetime:
    """Return an aware UTC datetime."""
    return datetime(*args, tzinfo=UTC)


def raw(
    notification_id: int,
    date: datetime,
    error_id: int | None,
    notification_type: str = "WARNING",
) -> dict[str, Any]:
    """Return a raw API notification of the test facility."""
    return {
        "id": notification_id,
        "subject": f"Synthetische Meldung {notification_id}",
        "unread": False,
        "notificationDate": date.isoformat(),
        "errorId": error_id,
        "notificationType": notification_type,
        "facilityId": FACILITY_ID,
        "facilityName": FACILITY_NAME,
    }


def ash_entity(hass: HomeAssistant, key: str) -> str:
    """Return the entity id of an ash box entity, resolved by unique id."""
    entity_id = er.async_get(hass).async_get_entity_id(
        ASH_BOX_PLATFORMS[key], DOMAIN, f"{FACILITY_ID}_ash_box_{key}"
    )
    assert entity_id is not None, f"no ash box entity {key}"
    return entity_id


def state_of(hass: HomeAssistant, key: str) -> Any:
    """Return the state object of an ash box entity."""
    state = hass.states.get(ash_entity(hass, key))
    assert state is not None, key
    return state


def as_datetime(value: Any) -> datetime | None:
    """Return an aware datetime from a datetime or ISO string attribute."""
    if value is None or value in (STATE_UNKNOWN, STATE_UNAVAILABLE):
        return None
    if isinstance(value, datetime):
        return value
    parsed = dt_util.parse_datetime(str(value))
    assert parsed is not None, value
    return parsed


def fill_level(hass: HomeAssistant) -> float | None:
    """Return the fill level in percent or None if unknown."""
    state = state_of(hass, "fill_level").state
    return None if state == STATE_UNKNOWN else float(state)


def fill_attributes(hass: HomeAssistant) -> dict[str, Any]:
    """Return the attributes of the fill level sensor."""
    return dict(state_of(hass, "fill_level").attributes)


def last_emptied(hass: HomeAssistant) -> datetime | None:
    """Return the state of the last emptied sensor."""
    return as_datetime(state_of(hass, "last_emptied").state)


def forecast(hass: HomeAssistant) -> datetime | None:
    """Return the state of the forecast sensor."""
    return as_datetime(state_of(hass, "full_forecast").state)


def capacity(hass: HomeAssistant) -> float:
    """Return the value of the capacity number."""
    return float(state_of(hass, "capacity").state)


async def refresh_main(hass: HomeAssistant, entry: MockConfigEntry) -> None:
    """Trigger a refresh of the main (parameter) coordinator."""
    await entry.runtime_data.async_refresh()
    await hass.async_block_till_done()


async def set_hours(
    hass: HomeAssistant, entry: MockConfigEntry, hours: OperationHours, value: float
) -> None:
    """Let the API report new operating hours and poll them."""
    hours.set(value)
    await refresh_main(hass, entry)


async def press_emptied(hass: HomeAssistant) -> None:
    """Press the 'ash box emptied' button."""
    await hass.services.async_call(
        "button", "press", {"entity_id": ash_entity(hass, "emptied")}, blocking=True
    )
    await hass.async_block_till_done()


async def set_capacity(hass: HomeAssistant, value: float) -> None:
    """Set the capacity number."""
    await hass.services.async_call(
        "number",
        "set_value",
        {"entity_id": ash_entity(hass, "capacity"), "value": value},
        blocking=True,
    )
    await hass.async_block_till_done()


async def notify(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: MagicMock,
    raws: list[dict[str, Any]],
) -> None:
    """Let the cloud return the given notifications and poll them."""
    set_notifications(client, raws)
    await refresh_notifications(hass, entry)


async def flush_store(hass: HomeAssistant, freezer: FrozenDateTimeFactory) -> None:
    """Run delayed store writes (they need a moving clock)."""
    for seconds in (30, 120, 600):
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()


def store_key(entry: MockConfigEntry) -> str:
    """Return the storage key of the ash box state of an entry."""
    return f"{DOMAIN}.{entry.entry_id}.ash_box"


def find_values(data: Any, key: str) -> list[Any]:
    """Return every value stored under `key` anywhere in nested data."""
    found: list[Any] = []
    if isinstance(data, dict):
        for k, v in data.items():
            if k == key:
                found.append(v)
            found.extend(find_values(v, key))
    elif isinstance(data, list):
        for item in data:
            found.extend(find_values(item, key))
    return found


async def import_operation_hours(
    hass: HomeAssistant, hours_at: Any, days: int = 10
) -> None:
    """Import hourly max statistics for the operating-hours sensor.

    Like an existing installation, the sensor is already in the entity registry
    (the statistics belong to it) before the integration starts.
    """
    er.async_get(hass).async_get_or_create(
        "sensor",
        DOMAIN,
        OPERATION_HOURS_UNIQUE_ID,
        suggested_object_id=OPERATION_HOURS_ENTITY.removeprefix("sensor."),
    )
    rows = []
    start = NOW - timedelta(days=days)
    while start < NOW:
        value = hours_at(start + timedelta(hours=1))
        rows.append({"start": start, "mean": value, "min": value, "max": value})
        start += timedelta(hours=1)
    recorder_statistics.async_import_statistics(
        hass,
        {
            "mean_type": StatisticMeanType.ARITHMETIC,
            "has_sum": False,
            "name": None,
            "source": "recorder",
            "statistic_id": OPERATION_HOURS_ENTITY,
            "unit_class": DurationConverter.UNIT_CLASS,
            "unit_of_measurement": "h",
        },
        rows,
    )
    await async_wait_recording_done(hass)


def heating_hours(when: datetime) -> float:
    """Synthetic winter operation: 9 h/day, 6000 h at NOW."""
    return 6000 - HOURS_PER_DAY * (NOW - when) / timedelta(days=1)


def assert_forecast_between(
    hass: HomeAssistant, remaining: float, min_rate: float, max_rate: float
) -> None:
    """Assert the forecast lies within the range of plausible rates."""
    value = forecast(hass)
    assert value is not None
    now = dt_util.utcnow()
    assert now + timedelta(days=remaining / max_rate) <= value
    assert value <= now + timedelta(days=remaining / min_rate)


@pytest.fixture
async def ash_box(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> MockConfigEntry:
    """Set up the integration (no recorder) with operating hours at NOW."""
    freezer.move_to(NOW)
    await setup_integration(hass, config_entry)
    return config_entry


# --- Entities --------------------------------------------------------------


async def test_no_ash_box_entities_without_operation_hours(
    hass: HomeAssistant, init_integration: MockConfigEntry
) -> None:
    """A facility without an operationHours parameter gets no ash box entities."""
    entity_registry = er.async_get(hass)
    for key, platform in ASH_BOX_PLATFORMS.items():
        assert (
            entity_registry.async_get_entity_id(
                platform, DOMAIN, f"{FACILITY_ID}_ash_box_{key}"
            )
            is None
        ), key


async def test_entities_on_facility_device_with_translated_names(
    hass: HomeAssistant, ash_box: MockConfigEntry
) -> None:
    """All five entities exist on the facility device with the spec names."""
    entity_registry = er.async_get(hass)
    facility_device = dr.async_get(hass).async_get_device_by_identifier(
        (DOMAIN, "facility", FACILITY_ID), ash_box.entry_id
    )
    assert facility_device is not None
    for key, name in ASH_BOX_NAMES.items():
        entity_id = ash_entity(hass, key)
        entry = entity_registry.async_get(entity_id)
        assert entry.device_id == facility_device.id, key
        assert entry.translation_key == f"ash_box_{key}", key
        assert hass.states.get(entity_id).attributes[ATTR_FRIENDLY_NAME] == (
            f"{FACILITY_NAME} {name}"
        ), key


async def test_entity_metadata(hass: HomeAssistant, ash_box: MockConfigEntry) -> None:
    """Units, device/state classes and number limits follow the spec."""
    entity_registry = er.async_get(hass)

    fill = state_of(hass, "fill_level")
    assert fill.attributes[ATTR_UNIT_OF_MEASUREMENT] == "%"
    assert fill.attributes["state_class"] == "measurement"

    for key in ("full_forecast", "last_emptied", "boiler_stop"):
        assert state_of(hass, key).attributes["device_class"] == "timestamp", key

    number = state_of(hass, "capacity")
    assert number.attributes[ATTR_UNIT_OF_MEASUREMENT] == "h"
    assert number.attributes["min"] == 20
    assert number.attributes["max"] == 2000
    assert number.attributes["step"] == 1
    assert number.attributes["mode"] == "box"
    assert (
        entity_registry.async_get(ash_entity(hass, "capacity")).entity_category
        is EntityCategory.CONFIG
    )
    assert float(number.state) == DEFAULT_CAPACITY


async def test_unknown_until_first_emptying(
    hass: HomeAssistant, ash_box: MockConfigEntry
) -> None:
    """Without stored state and without any 179 nothing is known yet."""
    assert fill_level(hass) is None
    assert last_emptied(hass) is None
    assert forecast(hass) is None


# --- Emptying via button ---------------------------------------------------


async def test_button_press_empties_box(
    hass: HomeAssistant, ash_box: MockConfigEntry
) -> None:
    """Pressing the button sets fill 0 % and last emptied to now."""
    await press_emptied(hass)

    assert fill_level(hass) == 0
    assert last_emptied(hass) == NOW
    attributes = fill_attributes(hass)
    assert attributes["operating_hours_since_emptied"] == 0
    assert attributes["capacity_hours"] == DEFAULT_CAPACITY
    assert attributes["overdue"] is False
    assert as_datetime(attributes["last_emptied"]) == NOW
    assert attributes["emptied_source"] == "button"
    assert attributes["learned_cycles"] == []


async def test_fill_level_rises_with_operating_hours(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Fill level = hours since emptying / capacity."""
    await press_emptied(hass)

    freezer.tick(timedelta(days=5))
    await set_hours(hass, ash_box, operation_hours, 6055)

    assert fill_level(hass) == pytest.approx(55 / 220 * 100)
    assert fill_attributes(hass)["operating_hours_since_emptied"] == pytest.approx(55)
    assert fill_attributes(hass)["overdue"] is False


async def test_fill_level_clamped_and_overdue(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Beyond the capacity the level stays 100 %, overdue and no forecast."""
    await press_emptied(hass)

    freezer.tick(timedelta(days=30))
    await set_hours(hass, ash_box, operation_hours, 6300)

    assert fill_level(hass) == 100
    attributes = fill_attributes(hass)
    assert attributes["overdue"] is True
    assert attributes["operating_hours_since_emptied"] == pytest.approx(300)
    assert forecast(hass) is None


async def test_fill_level_never_negative(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
) -> None:
    """Decreasing hours (e.g. counter glitch) clamp the level to 0 %."""
    await press_emptied(hass)
    await set_hours(hass, ash_box, operation_hours, 5990)

    assert fill_level(hass) == 0


async def test_fill_level_unknown_without_operating_hours(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
) -> None:
    """Missing operating hours make the fill level unknown, not an error."""
    await press_emptied(hass)
    await set_hours(hass, ash_box, operation_hours, None)

    assert ash_box.runtime_data.last_update_success
    assert fill_level(hass) is None


async def test_second_press_within_six_hours_is_ignored(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Any emptying within 6 h after the previous one is the same emptying."""
    await press_emptied(hass)
    freezer.tick(timedelta(hours=2))
    await set_hours(hass, ash_box, operation_hours, 6002)

    await press_emptied(hass)

    assert last_emptied(hass) == NOW
    assert fill_attributes(hass)["operating_hours_since_emptied"] == pytest.approx(2)


# --- Emptying via notification 179 -----------------------------------------


async def test_notification_179_empties_box(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A new 'ash box removed' notification counts as emptying at its date."""
    await notify(hass, ash_box, mock_froeling, [raw(5001, NOW, 179, "ERROR")])

    assert last_emptied(hass) == NOW
    assert fill_level(hass) == 0
    assert fill_attributes(hass)["emptied_source"] == "notification"

    freezer.tick(timedelta(days=10))
    await set_hours(hass, ash_box, operation_hours, 6110)
    assert fill_level(hass) == pytest.approx(50)


async def test_179_after_button_press_is_deduplicated(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The 179 of the same emptying 1 h after the button press is ignored."""
    await press_emptied(hass)
    freezer.tick(timedelta(hours=1))
    await set_hours(hass, ash_box, operation_hours, 6001)

    await notify(
        hass,
        ash_box,
        mock_froeling,
        [raw(5001, NOW + timedelta(hours=1), 179, "ERROR")],
    )

    assert last_emptied(hass) == NOW
    assert fill_attributes(hass)["emptied_source"] == "button"
    assert fill_attributes(hass)["operating_hours_since_emptied"] == pytest.approx(1)


async def test_several_179_belong_to_one_emptying(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """A burst of 179 within minutes/hours is one emptying (the first one)."""
    first = NOW - timedelta(hours=3)
    await notify(
        hass,
        ash_box,
        mock_froeling,
        [
            raw(5001, first, 179, "ERROR"),
            raw(5002, first + timedelta(minutes=20), 179, "ERROR"),
            raw(5003, first + timedelta(hours=2), 179, "ERROR"),
        ],
    )

    assert last_emptied(hass) == first
    assert fill_attributes(hass)["emptied_source"] == "notification"


async def test_179_more_than_six_hours_later_is_a_new_emptying(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Outside the dedup window a 179 is a new emptying."""
    await press_emptied(hass)
    freezer.tick(timedelta(hours=7))
    await set_hours(hass, ash_box, operation_hours, 6007)

    later = NOW + timedelta(hours=7)
    await notify(hass, ash_box, mock_froeling, [raw(5001, later, 179, "ERROR")])

    assert last_emptied(hass) == later
    assert fill_attributes(hass)["emptied_source"] == "notification"
    assert fill_level(hass) == 0


async def test_already_processed_179_is_not_reapplied(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A later button press is not overridden by an old, handled 179."""
    notification = raw(5001, NOW, 179, "ERROR")
    await notify(hass, ash_box, mock_froeling, [notification])

    freezer.tick(timedelta(days=3))
    await set_hours(hass, ash_box, operation_hours, 6027)
    await press_emptied(hass)
    await notify(hass, ash_box, mock_froeling, [notification])

    assert last_emptied(hass) == NOW + timedelta(days=3)
    assert fill_attributes(hass)["emptied_source"] == "button"


# --- Learning from notification 173 ----------------------------------------


async def full_box(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    client: MagicMock,
    hours: OperationHours,
    freezer: FrozenDateTimeFactory,
    notification_id: int,
    hours_value: float,
    notification_type: str = "WARNING",
) -> datetime:
    """Advance time, raise the hours and report 'ash box full' (173) now."""
    freezer.tick(timedelta(days=20))
    await set_hours(hass, entry, hours, hours_value)
    when = dt_util.utcnow()
    await notify(
        hass, entry, client, [raw(notification_id, when, 173, notification_type)]
    )
    return when


async def empty_box(
    hass: HomeAssistant,
    entry: MockConfigEntry,
    hours: OperationHours,
    freezer: FrozenDateTimeFactory,
    hours_value: float,
) -> None:
    """Advance time a little, raise the hours and press the button."""
    freezer.tick(timedelta(hours=8))
    await set_hours(hass, entry, hours, hours_value)
    await press_emptied(hass)


async def test_173_learns_cycle_and_capacity_after_second_cycle(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Cycles are learned from 173; capacity = median once 2 cycles exist."""
    await press_emptied(hass)  # at 6000 h

    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6230)
    assert fill_attributes(hass)["learned_cycles"] == [pytest.approx(230)]
    assert capacity(hass) == DEFAULT_CAPACITY  # one cycle is not enough

    await empty_box(hass, ash_box, operation_hours, freezer, 6232)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5002, 6432)

    assert fill_attributes(hass)["learned_cycles"] == [
        pytest.approx(230),
        pytest.approx(200),
    ]
    assert capacity(hass) == 215
    assert fill_attributes(hass)["capacity_hours"] == 215
    assert fill_level(hass) == pytest.approx(200 / 215 * 100)
    assert fill_attributes(hass)["overdue"] is False


async def test_escalated_173_counts_only_once(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """WARNING 173 and the ERROR 173 a day later make one cycle."""
    await press_emptied(hass)
    warning = await full_box(
        hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6220
    )

    freezer.tick(timedelta(days=1))
    await set_hours(hass, ash_box, operation_hours, 6229)
    await notify(
        hass,
        ash_box,
        mock_froeling,
        [
            raw(5001, warning, 173, "WARNING"),
            raw(5002, dt_util.utcnow(), 173, "ERROR"),
        ],
    )

    assert fill_attributes(hass)["learned_cycles"] == [pytest.approx(220)]


# 69 h is a real outlier; the window for 220 h is 73.3..660 h.
@pytest.mark.parametrize("hours_at_full", [6069, 6073, 6661])
async def test_implausible_cycle_is_rejected(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
    hours_at_full: float,
) -> None:
    """Cycles outside capacity/3..3x capacity (73.3..660 h) are ignored."""
    await press_emptied(hass)
    await full_box(
        hass, ash_box, mock_froeling, operation_hours, freezer, 5001, hours_at_full
    )

    assert fill_attributes(hass)["learned_cycles"] == []
    assert capacity(hass) == DEFAULT_CAPACITY


async def test_rejected_cycle_still_marks_box_as_reported_full(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After a rejected 173 a later 173 of the same filling is not learned."""
    await press_emptied(hass)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6050)

    freezer.tick(timedelta(days=15))
    await set_hours(hass, ash_box, operation_hours, 6220)
    await notify(
        hass, ash_box, mock_froeling, [raw(5002, dt_util.utcnow(), 173, "ERROR")]
    )

    assert fill_attributes(hass)["learned_cycles"] == []


async def test_cycle_bounds_are_inclusive(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Cycles inside the window (here 110 h and 440 h) are accepted."""
    await press_emptied(hass)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6110)
    await empty_box(hass, ash_box, operation_hours, freezer, 6112)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5002, 6552)

    assert fill_attributes(hass)["learned_cycles"] == [
        pytest.approx(110),
        pytest.approx(440),
    ]
    assert capacity(hass) == 275


async def test_173_before_emptying_is_not_learned(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """A 173 dated before the last emptying does not count."""
    await press_emptied(hass)
    await notify(
        hass,
        ash_box,
        mock_froeling,
        [raw(5001, NOW - timedelta(days=1), 173, "WARNING")],
    )

    assert fill_attributes(hass)["learned_cycles"] == []


# --- Capacity number -------------------------------------------------------


async def test_capacity_number_sets_and_persists(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Setting the capacity changes the fill level and is stored."""
    await press_emptied(hass)
    await set_hours(hass, ash_box, operation_hours, 6150)

    await set_capacity(hass, 300)

    assert capacity(hass) == 300
    assert fill_attributes(hass)["capacity_hours"] == 300
    assert fill_level(hass) == pytest.approx(50)

    await flush_store(hass, freezer)
    stored = hass_storage[store_key(ash_box)]
    assert stored["version"] == 1
    assert 300 in find_values(stored["data"], "capacity")


async def test_manual_capacity_keeps_cycles(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A manual capacity does not delete the learned cycles."""
    await press_emptied(hass)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6230)

    await set_capacity(hass, 250)

    assert capacity(hass) == 250
    assert fill_attributes(hass)["learned_cycles"] == [pytest.approx(230)]


# --- Persistence -----------------------------------------------------------


async def test_state_is_stored(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ash_box: MockConfigEntry,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The emptying is persisted with UTC date, hours and source."""
    await press_emptied(hass)
    await flush_store(hass, freezer)

    data = hass_storage[store_key(ash_box)]["data"]
    (stored_last,) = find_values(data, "last_emptied")
    assert datetime.fromisoformat(stored_last) == NOW
    assert datetime.fromisoformat(stored_last).utcoffset() == timedelta(0)
    assert find_values(data, "hours_at_emptied") == [pytest.approx(6000)]
    assert find_values(data, "source") == ["button"]


async def test_state_survives_restart(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Emptying, learned cycles and capacity are restored after a reload."""
    await press_emptied(hass)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6230)
    await set_capacity(hass, 240)
    await flush_store(hass, freezer)

    assert await hass.config_entries.async_reload(ash_box.entry_id)
    await hass.async_block_till_done()
    assert ash_box.state is ConfigEntryState.LOADED

    assert last_emptied(hass) == NOW
    assert capacity(hass) == 240
    attributes = fill_attributes(hass)
    assert attributes["emptied_source"] == "button"
    assert attributes["learned_cycles"] == [pytest.approx(230)]
    assert attributes["operating_hours_since_emptied"] == pytest.approx(230)
    # The 173 of this filling was already counted before the restart.
    await notify(
        hass, ash_box, mock_froeling, [raw(5002, dt_util.utcnow(), 173, "ERROR")]
    )
    assert fill_attributes(hass)["learned_cycles"] == [pytest.approx(230)]


# --- Initial state ---------------------------------------------------------


async def test_initial_state_from_newest_179_in_history(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Without stored state the newest 179 is the last emptying ('initial')."""
    freezer.move_to(NOW)
    newest = NOW - timedelta(days=5)
    set_notifications(
        mock_froeling,
        [
            raw(4001, NOW - timedelta(days=41), 173, "WARNING"),
            raw(4002, NOW - timedelta(days=40), 179, "ERROR"),
            raw(4003, newest, 179, "ERROR"),
        ],
    )
    await setup_integration(hass, config_entry)

    assert last_emptied(hass) == newest
    attributes = fill_attributes(hass)
    assert attributes["emptied_source"] == "initial"
    assert attributes["learned_cycles"] == []


# --- Forecast with recorder statistics -------------------------------------


async def test_forecast_from_recorder_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The rate comes from the hourly max statistics of the hours sensor."""
    freezer.move_to(NOW)
    await import_operation_hours(hass, heating_hours)
    await setup_integration(hass, config_entry)
    assert (
        er.async_get(hass).async_get_entity_id(
            "sensor", DOMAIN, OPERATION_HOURS_UNIQUE_ID
        )
        == OPERATION_HOURS_ENTITY
    )

    await press_emptied(hass)

    rate = state_of(hass, "full_forecast").attributes["operating_hours_per_day"]
    assert 8.8 <= rate <= 9.1
    assert_forecast_between(hass, DEFAULT_CAPACITY, 8.8, 9.1)


async def test_initial_state_hours_from_recorder_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Hours at a past 179 are taken from the statistics, not 'now'."""
    freezer.move_to(NOW)
    await import_operation_hours(hass, heating_hours)
    emptied = NOW - timedelta(days=5)
    set_notifications(mock_froeling, [raw(4001, emptied, 179, "ERROR")])
    await setup_integration(hass, config_entry)

    assert last_emptied(hass) == emptied
    assert fill_attributes(hass)["emptied_source"] == "initial"
    used = fill_attributes(hass)["operating_hours_since_emptied"]
    assert 44 <= used <= 46  # 5 days at 9 h/day
    assert fill_level(hass) == pytest.approx(used / DEFAULT_CAPACITY * 100, abs=0.1)
    assert_forecast_between(hass, DEFAULT_CAPACITY - used, 8.8, 9.1)


async def test_179_hours_from_recorder_statistics(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 179 that arrives late uses the hours at its date."""
    freezer.move_to(NOW)
    await import_operation_hours(hass, heating_hours)
    await setup_integration(hass, config_entry)

    emptied = NOW - timedelta(days=2)
    await notify(hass, config_entry, mock_froeling, [raw(5001, emptied, 179, "ERROR")])

    assert last_emptied(hass) == emptied
    used = fill_attributes(hass)["operating_hours_since_emptied"]
    assert 17 <= used <= 19  # 2 days at 9 h/day


async def test_no_forecast_when_heating_is_off(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Below 0.5 h/day (summer) there is no forecast, but a fill level."""
    freezer.move_to(NOW)
    await import_operation_hours(hass, lambda when: 6000)
    await setup_integration(hass, config_entry)

    await press_emptied(hass)

    assert fill_level(hass) == 0
    assert forecast(hass) is None


async def test_statistics_failure_does_not_break_refresh(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Errors reading statistics never fail the coordinators or entities."""
    freezer.move_to(NOW)
    with ExitStack() as stack:
        failing = MagicMock(side_effect=RuntimeError("statistics broken"))
        stack.enter_context(
            patch.object(recorder_statistics, "statistics_during_period", failing)
        )
        try:
            module = importlib.import_module(
                "custom_components.froeling_connect.ash_box"
            )
        except ImportError:
            module = None
        if module is not None and hasattr(module, "statistics_during_period"):
            stack.enter_context(
                patch.object(module, "statistics_during_period", failing)
            )

        await setup_integration(hass, config_entry)
        await press_emptied(hass)
        freezer.tick(timedelta(hours=2))
        await set_hours(hass, config_entry, operation_hours, 6002)
        await notify(
            hass, config_entry, mock_froeling, [raw(5001, NOW, 173, "WARNING")]
        )

        assert config_entry.state is ConfigEntryState.LOADED
        assert config_entry.runtime_data.last_update_success
        assert config_entry.runtime_data.notifications.last_update_success
        assert fill_level(hass) == pytest.approx(2 / 220 * 100)
        assert hass.states.get(OPERATION_HOURS_ENTITY).state != STATE_UNAVAILABLE


# --- Forecast without recorder (in-memory samples) -------------------------


async def test_forecast_from_in_memory_samples(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Without recorder the rate comes from polled samples (>= 1 day)."""
    assert "recorder" not in hass.config.components
    await press_emptied(hass)
    assert forecast(hass) is None  # less than one day of data

    value = 6000.0
    for _ in range(8):
        freezer.tick(timedelta(days=1))
        value += HOURS_PER_DAY
        await set_hours(hass, ash_box, operation_hours, value)

    used = value - 6000
    rate = state_of(hass, "full_forecast").attributes["operating_hours_per_day"]
    assert rate == pytest.approx(HOURS_PER_DAY, abs=0.1)
    expected = dt_util.utcnow() + timedelta(days=(DEFAULT_CAPACITY - used) / 9)
    assert abs(forecast(hass) - expected) < timedelta(hours=1)


async def test_no_forecast_without_emptying(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Even with a known rate there is no forecast before the first emptying."""
    value = 6000.0
    for _ in range(3):
        freezer.tick(timedelta(days=1))
        value += HOURS_PER_DAY
        await set_hours(hass, ash_box, operation_hours, value)

    assert forecast(hass) is None
    assert fill_level(hass) is None


# --- Pure functions (names as implemented in ash_box.py) -------------------

T0 = utc(2026, 11, 1, 8)


@pytest.mark.parametrize(
    ("offset", "expected"),
    [
        (timedelta(hours=-1), False),
        (timedelta(0), False),
        (timedelta(hours=1), False),
        (timedelta(hours=6), False),
        (timedelta(hours=6, seconds=1), True),
        (timedelta(days=3), True),
    ],
)
def test_dedup_boundary(offset: timedelta, expected: bool) -> None:
    """Up to and including 6 h after the last emptying is the same emptying."""
    assert ab.is_new_emptying(T0, T0 + offset) is expected


def test_dedup_without_previous_emptying() -> None:
    """Without a known emptying every emptying is new."""
    assert ab.is_new_emptying(None, T0) is True


@pytest.mark.parametrize(
    ("cycle", "expected"),
    [
        (69, False),
        (73.3, False),
        (220 / 3, True),
        (220, True),
        (600, True),
        (660, True),
        (660.1, False),
    ],
)
def test_cycle_acceptance_bounds(cycle: float, expected: bool) -> None:
    """Cycles between a third and 3x the capacity (inclusive) are accepted."""
    assert ab.accept_cycle(cycle, 220) is expected


@pytest.mark.parametrize(
    ("cycle", "capacity", "expected"),
    [
        (19.9, 30, False),
        (20, 30, True),
        (2000, 1000, True),
        (2000.1, 1000, False),
    ],
)
def test_cycle_acceptance_absolute_bounds(
    cycle: float, capacity: float, expected: bool
) -> None:
    """Cycles must also lie within MIN_CAPACITY..MAX_CAPACITY (inclusive)."""
    assert ab.accept_cycle(cycle, capacity) is expected


@pytest.mark.parametrize(
    ("cycles", "expected"),
    [
        ([], None),
        ([222], None),
        ([222, 183], 202),
        ([200, 210, 230], 210),
        # Only the newest five count: median of 300, 310, 320, 330, 340.
        ([10, 20, 30, 300, 310, 320, 330, 340], 320),
        ([200.4, 200.4, 200.4], 200),
    ],
)
def test_learned_capacity_median_of_last_five(
    cycles: list[float], expected: float | None
) -> None:
    """Capacity = rounded median of the newest five cycles, needs two."""
    assert ab.learned_capacity(cycles) == expected


@pytest.mark.parametrize(
    ("used", "expected", "overdue"),
    [(0, 0, False), (110, 50, False), (220, 100, False), (300, 100, True)],
)
def test_fill_level_clamp_and_overdue(
    used: float, expected: float, overdue: bool
) -> None:
    """Fill level is capped at 100 %; overdue only beyond the capacity."""
    assert ab.fill_level(used, 220) == pytest.approx(expected)
    assert ab.is_overdue(used, 220) is overdue


def test_hours_used_never_negative() -> None:
    """A decreasing counter yields 0 used hours."""
    assert ab.hours_used(990, 1000) == 0
    assert ab.hours_used(1055, 1000) == 55


def test_forecast_datetime() -> None:
    """Forecast = now + remaining hours / rate days."""
    assert ab.forecast_full(T0, 40, 220, 9) == T0 + timedelta(days=20)


@pytest.mark.parametrize(
    ("used", "rate"),
    [(40, None), (40, 0), (40, 0.49), (221, 9)],
)
def test_forecast_none_cases(used: float, rate: float | None) -> None:
    """No forecast without rate, with heating off or when overdue."""
    assert ab.forecast_full(T0, used, 220, rate) is None


def test_forecast_at_minimum_rate() -> None:
    """0.5 h/day is still a valid rate."""
    assert ab.forecast_full(T0, 219, 220, 0.5) == T0 + timedelta(days=2)


def test_interpolate_hours() -> None:
    """Linear interpolation between samples, None before the first one."""
    samples = [(T0, 1000.0), (T0 + timedelta(days=1), 1010.0)]
    assert ab.interpolate_hours(samples, T0 - timedelta(hours=1)) is None
    assert ab.interpolate_hours(samples, T0) == 1000
    assert ab.interpolate_hours(samples, T0 + timedelta(hours=12)) == pytest.approx(
        1005
    )
    assert ab.interpolate_hours(samples, T0 + timedelta(days=1)) == 1010
    assert ab.interpolate_hours([], T0) is None


def test_rate_from_samples_needs_one_day() -> None:
    """Less than one day of samples gives no rate."""
    samples = [(T0, 1000.0)]
    assert ab.rate_from_samples(samples, T0 + timedelta(hours=23), 1008) is None
    assert ab.rate_from_samples(samples, T0 + timedelta(days=2), 1018) == pytest.approx(
        9
    )


def test_hours_from_statistics_uses_row_containing_or_before() -> None:
    """The max of the hourly row containing (or just before) the time is used."""
    rows = [
        {"start": T0.timestamp(), "max": 1000.0},
        {"start": (T0 + timedelta(hours=1)).timestamp(), "max": 1001.0},
        {"start": (T0 + timedelta(hours=5)).timestamp(), "max": 1003.0},
    ]
    assert ab.hours_from_statistics(rows, T0 - timedelta(minutes=1)) is None
    assert ab.hours_from_statistics(rows, T0 + timedelta(minutes=30)) == (T0, 1000)
    assert ab.hours_from_statistics(rows, T0 + timedelta(hours=3)) == (
        T0 + timedelta(hours=1),
        1001,
    )
    assert ab.hours_from_statistics(rows, T0 + timedelta(days=1)) == (
        T0 + timedelta(hours=5),
        1003,
    )


def test_rate_from_statistics_uses_actual_span() -> None:
    """Regression: the rate divides by the span since the row used, not 7 days."""
    # Gap in the statistics: the row before now - 7 days is 10 days old.
    row = (T0, 1000.0)
    assert ab.rate_from_statistics(row, T0 + timedelta(days=10), 1090) == (
        pytest.approx(9)
    )
    assert ab.rate_from_statistics(row, T0 + timedelta(hours=23), 1008) is None
    assert ab.rate_from_statistics(None, T0, 1000) is None


# --- Regressions from code review ------------------------------------------


async def test_far_off_capacity_corrects_itself(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Regression: real cycles of 600 h are learned despite the 220 h default."""
    await press_emptied(hass)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6600)
    await empty_box(hass, ash_box, operation_hours, freezer, 6602)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5002, 7202)

    assert fill_attributes(hass)["learned_cycles"] == [
        pytest.approx(600),
        pytest.approx(600),
    ]
    assert capacity(hass) == 600


async def test_old_179_without_hours_history_leaves_fill_unknown(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Regression: an old 179 without known hours does not use the current hours."""
    emptied = NOW - timedelta(days=2)
    await notify(hass, ash_box, mock_froeling, [raw(5001, emptied, 179, "ERROR")])

    assert last_emptied(hass) == emptied
    assert fill_level(hass) is None
    assert forecast(hass) is None

    # A recent 179 (within 6 h) may still use the current operating hours.
    recent = NOW - timedelta(hours=1)
    await notify(
        hass,
        ash_box,
        mock_froeling,
        [raw(5001, emptied, 179, "ERROR"), raw(5002, recent, 179, "ERROR")],
    )
    assert last_emptied(hass) == recent
    assert fill_level(hass) == 0


async def test_no_saves_after_unload(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    ash_box: MockConfigEntry,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Regression: after unload the tracker never writes its store again."""
    tracker = ash_box.runtime_data.ash_box
    coordinator = ash_box.runtime_data
    await press_emptied(hass)
    assert await hass.config_entries.async_unload(ash_box.entry_id)
    await hass.async_block_till_done()
    assert store_key(ash_box) in hass_storage  # written on unload
    hass_storage.pop(store_key(ash_box))

    operation_hours.set(6100)
    await coordinator.async_refresh()
    freezer.tick(timedelta(days=2))
    tracker._record_samples()
    await tracker._async_save()
    await flush_store(hass, freezer)

    assert store_key(ash_box) not in hass_storage


async def test_corrupt_facility_state_keeps_other_facilities(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Regression: invalid state of one facility does not wipe the others."""
    freezer.move_to(NOW)
    other = {"last_emptied": NOW.isoformat(), "hours_at_emptied": 1.0}
    hass_storage[store_key(config_entry)] = {
        "version": 1,
        "key": store_key(config_entry),
        "data": {
            "facilities": {
                str(FACILITY_ID): {"last_emptied": "garbage", "cycles": "x"},
                "99999": other,
            }
        },
    }
    await setup_integration(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert last_emptied(hass) is None
    await press_emptied(hass)

    facilities = hass_storage[store_key(config_entry)]["data"]["facilities"]
    assert facilities["99999"] == other
    assert facilities[str(FACILITY_ID)]["source"] == "button"


async def test_unreadable_store_is_not_overwritten(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """Regression: if the store cannot be loaded, nothing is saved."""
    freezer.move_to(NOW)
    with patch.object(
        ab.Store, "async_load", AsyncMock(side_effect=ValueError("broken"))
    ):
        await setup_integration(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    tracker = config_entry.runtime_data.ash_box
    await tracker._async_save()
    await flush_store(hass, freezer)

    assert store_key(config_entry) not in hass_storage


# --- Boiler stop after "ash box full" (max. 20 h) ---------------------------


def boiler_stop(hass: HomeAssistant) -> datetime | None:
    """Return the state of the boiler stop sensor."""
    return as_datetime(state_of(hass, "boiler_stop").state)


def boiler_stop_attributes(hass: HomeAssistant) -> dict[str, Any]:
    """Return the attributes of the boiler stop sensor."""
    return dict(state_of(hass, "boiler_stop").attributes)


async def test_boiler_stop_unknown_without_full_box(
    hass: HomeAssistant, ash_box: MockConfigEntry
) -> None:
    """Without "ash box full" since the last emptying there is no stop time."""
    await press_emptied(hass)

    assert boiler_stop(hass) is None
    assert boiler_stop_attributes(hass)["full_reported_at"] is None
    assert boiler_stop_attributes(hass)["limit_hours"] == 20


async def test_boiler_stop_20_hours_after_first_full_warning(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """The stop time is the first 173 since emptying plus 20 hours.

    The escalated ERROR 173 later does not move it.
    """
    await press_emptied(hass)
    warning = await full_box(
        hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6220
    )

    assert boiler_stop(hass) == warning + timedelta(hours=20)
    assert as_datetime(boiler_stop_attributes(hass)["full_reported_at"]) == warning

    freezer.tick(timedelta(hours=29))
    await notify(
        hass,
        ash_box,
        mock_froeling,
        [
            raw(5001, warning, 173, "WARNING"),
            raw(5002, dt_util.utcnow(), 173, "ERROR"),
        ],
    )

    assert boiler_stop(hass) == warning + timedelta(hours=20)


async def test_boiler_stop_cleared_by_emptying(
    hass: HomeAssistant,
    ash_box: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """After emptying (button or 179) the old warning no longer counts."""
    await press_emptied(hass)
    await full_box(hass, ash_box, mock_froeling, operation_hours, freezer, 5001, 6220)
    assert boiler_stop(hass) is not None

    await empty_box(hass, ash_box, operation_hours, freezer, 6225)

    assert boiler_stop(hass) is None


async def test_boiler_stop_ignores_full_before_emptying(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A 173 from before the last 179 (from the history) does not count."""
    freezer.move_to(NOW)
    set_notifications(
        mock_froeling,
        [
            raw(4001, NOW - timedelta(days=6), 173, "WARNING"),
            raw(4002, NOW - timedelta(days=5), 179, "ERROR"),
        ],
    )
    await setup_integration(hass, config_entry)

    assert last_emptied(hass) == NOW - timedelta(days=5)
    assert boiler_stop(hass) is None


async def test_boiler_stop_from_warning_before_setup(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    operation_hours: OperationHours,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A warning that arrived before Home Assistant started still counts."""
    freezer.move_to(NOW)
    warning = NOW - timedelta(hours=3)
    set_notifications(
        mock_froeling,
        [
            raw(4002, NOW - timedelta(days=30), 179, "ERROR"),
            raw(4003, warning, 173, "WARNING"),
        ],
    )
    await setup_integration(hass, config_entry)

    assert boiler_stop(hass) == warning + timedelta(hours=20)
