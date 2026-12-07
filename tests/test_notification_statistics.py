"""Tests for the notification history imported as long-term statistics."""

from __future__ import annotations

import functools
from collections.abc import Generator
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from freezegun.api import FrozenDateTimeFactory
from homeassistant.components.recorder import Recorder, get_instance
from homeassistant.components.recorder import statistics as recorder_statistics
from homeassistant.components.recorder.statistics import (
    get_metadata,
    statistics_during_period,
)
from homeassistant.config_entries import ConfigEntryState
from homeassistant.const import STATE_UNAVAILABLE
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.util import dt as dt_util
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)
from pytest_homeassistant_custom_component.components.recorder.common import (
    async_wait_recording_done,
)

from custom_components.froeling_connect import (
    notification_coordinator as notification_coordinator_module,
)
from custom_components.froeling_connect import (
    notification_history as notification_history_module,
)
from custom_components.froeling_connect.const import DOMAIN
from custom_components.froeling_connect.notification_history import (
    build_statistics,
    parse_description,
    statistic_key,
)

from .conftest import FACILITY_ID, FACILITY_NAME, setup_integration
from .test_notifications import (
    LAST_SENSOR,
    NOTIFICATION_ENTITIES,
    refresh_notifications,
    set_notifications,
)

ASH_BOX_FULL = "Aschebox voll, bitte entleeren"
ASH_BOX_REMOVED = "Aschebox zu lange offen, bzw. entfernt"
CONNECTION_LOST = "Der Kessel hat keine Verbindung mehr zum Connect-Server"

BODY_DE_173 = (
    "Warnung Heizung Testanlage (100000001) Fehler-ID: 173 "
    f"Beschreibung: {ASH_BOX_FULL} Datum: 10.01.2025, 08:15:00"
)
BODY_DE_179 = (
    "Fehler Heizung Testanlage (100000001) Fehler-ID: 179 "
    f"Beschreibung: {ASH_BOX_REMOVED} Datum: 10.01.2025, 09:05:00"
)
BODY_EN_173 = (
    "Warning Heating Testanlage (100000001) Error-ID: 173 "
    "Description: Ash box full, please empty Date: 01/10/2025, 08:15:00"
)
BODY_DE_CONNECTION = (
    "Fehler Heizung Testanlage (100000001) "
    f"Beschreibung: {CONNECTION_LOST} Datum: 02.02.2025, 02:10:00 (CET)"
)

STAT_PREFIX = f"{DOMAIN}:{FACILITY_ID}_notifications_"
STAT_173 = f"{STAT_PREFIX}code_173"
STAT_179 = f"{STAT_PREFIX}code_179"
STAT_0 = f"{STAT_PREFIX}code_0"
STAT_CONNECTION = f"{STAT_PREFIX}connection_losses"
STAT_OTHER = f"{STAT_PREFIX}other"


def utc(*args: int) -> datetime:
    """Return an aware UTC datetime."""
    return datetime(*args, tzinfo=UTC)


def raw(
    notification_id: int,
    date: str | None,
    notification_type: str | None,
    error_id: int | None,
    subject: str = "Synthetische Meldung",
) -> dict[str, Any]:
    """Return a raw API notification of the test facility."""
    return {
        "id": notification_id,
        "subject": subject,
        "unread": False,
        "notificationDate": date,
        "errorId": error_id,
        "notificationType": notification_type,
        "facilityId": FACILITY_ID,
        "facilityName": FACILITY_NAME,
    }


# Synthetic multi-year style history (oldest first).
HISTORY_RAW: list[dict[str, Any]] = [
    raw(2001, "2025-01-10T08:15:00+00:00", "WARNING", 173),
    # Escalated to ERROR in the same hour: same statistic, same bucket.
    raw(2002, "2025-01-10T08:45:00+00:00", "ERROR", 173),
    # Local time +01:00 -> 08:05 UTC, i.e. the 08:00 UTC bucket.
    raw(2003, "2025-01-10T09:05:00+01:00", "ERROR", 179),
    raw(2004, "2025-02-01T23:59:59+00:00", "WARNING", 173),
    # Connection loss: ERROR without error id.
    raw(2005, "2025-02-02T01:10:00+00:00", "ERROR", None),
    raw(2006, "2025-02-03T01:20:00+00:00", "ERROR", None),
    # Error id 0 (falsy!) is a real code.
    raw(2007, "2025-03-03T12:00:00+00:00", "ALARM", 0),
    raw(2008, "2025-03-04T06:30:00+00:00", "INFO", None),
]

EXPECTED_173 = [
    (utc(2025, 1, 10, 8), 2, 2),
    (utc(2025, 2, 1, 23), 1, 3),
]
EXPECTED_179 = [(utc(2025, 1, 10, 8), 1, 1)]
EXPECTED_0 = [(utc(2025, 3, 3, 12), 1, 1)]
EXPECTED_CONNECTION = [
    (utc(2025, 2, 2, 1), 1, 1),
    (utc(2025, 2, 3, 1), 1, 2),
]
EXPECTED_OTHER = [(utc(2025, 3, 4, 6), 1, 1)]


@pytest.fixture
def mock_recorder_before_hass(async_test_recorder: Any) -> None:
    """Prepare the recorder database before hass is created.

    The autouse custom-integration fixture creates hass before `recorder_mock`
    would; this override (as in HA core's recorder tests) keeps the order valid.
    It only prepares the recorder: tests without `recorder_mock` have none.
    """


@pytest.fixture
def initial_notifications_raw() -> list[dict[str, Any]]:
    """Override: the cloud returns the synthetic history at startup."""
    return [dict(n) for n in HISTORY_RAW]


def store_key(entry: MockConfigEntry) -> str:
    """Return the storage key of the notification history of an entry."""
    return f"{DOMAIN}.{entry.entry_id}.notification_history"


async def flush_delayed_save(hass: HomeAssistant) -> None:
    """Run the delayed (10 s) store write."""
    async_fire_time_changed(hass, dt_util.utcnow() + timedelta(seconds=11))
    await hass.async_block_till_done()


async def get_rows(
    hass: HomeAssistant, statistic_id: str
) -> list[tuple[datetime, float, float]]:
    """Return (start, state, sum) of all hourly rows of a statistic."""
    await async_wait_recording_done(hass)
    stats = await get_instance(hass).async_add_executor_job(
        statistics_during_period,
        hass,
        utc(2000, 1, 1),
        None,
        {statistic_id},
        "hour",
        None,
        {"state", "sum"},
    )
    return [
        (dt_util.utc_from_timestamp(row["start"]), row["state"], row["sum"])
        for row in stats.get(statistic_id, [])
    ]


async def get_domain_metadata(hass: HomeAssistant) -> dict[str, dict[str, Any]]:
    """Return the statistics metadata of this integration by statistic id."""
    await async_wait_recording_done(hass)
    metadata = await get_instance(hass).async_add_executor_job(
        functools.partial(get_metadata, hass, statistic_source=DOMAIN)
    )
    return {statistic_id: meta for statistic_id, (_, meta) in metadata.items()}


@pytest.fixture
def mock_import() -> Generator[MagicMock]:
    """Patch async_add_external_statistics wherever the integration may use it."""
    mock = MagicMock()
    with ExitStack() as stack:
        for module in (
            recorder_statistics,
            notification_history_module,
            notification_coordinator_module,
        ):
            if hasattr(module, "async_add_external_statistics"):
                stack.enter_context(
                    patch.object(module, "async_add_external_statistics", mock)
                )
        yield mock


# --- parse_description -----------------------------------------------------


def test_parse_description_german_body() -> None:
    """The text between 'Beschreibung:' and ' Datum:' is the description."""
    assert parse_description(BODY_DE_173) == ASH_BOX_FULL


def test_parse_description_german_connection_loss_body() -> None:
    """Bodies without error id (connection loss) are parsed too."""
    assert parse_description(BODY_DE_CONNECTION) == CONNECTION_LOST


def test_parse_description_english_body() -> None:
    """The text between 'Description:' and ' Date:' is the description."""
    assert parse_description(BODY_EN_173) == "Ash box full, please empty"


def test_parse_description_trims_whitespace() -> None:
    """Surrounding whitespace of the description is removed."""
    body = f"Fehler-ID: 179 Beschreibung:   {ASH_BOX_REMOVED}   Datum: 10.01.2025"
    assert parse_description(body) == ASH_BOX_REMOVED


def test_parse_description_without_labels_returns_none() -> None:
    """A body without description/date labels yields None."""
    assert parse_description("Wartung in 30 Tagen fällig") is None


def test_parse_description_labels_are_case_sensitive() -> None:
    """Lower-case labels do not match."""
    assert parse_description(f"beschreibung: {ASH_BOX_FULL} datum: 1.1.2025") is None


def test_parse_description_none_returns_none() -> None:
    """A missing body yields None."""
    assert parse_description(None) is None


# --- statistic_key ---------------------------------------------------------


def record(
    date: str = "2025-01-10T08:15:00+00:00",
    notification_type: str | None = "WARNING",
    error_id: int | None = None,
) -> dict[str, Any]:
    """Return a stored history record."""
    return {
        "date": date,
        "facility_id": FACILITY_ID,
        "type": notification_type,
        "error_id": error_id,
    }


@pytest.mark.parametrize(
    ("notification_type", "error_id", "expected"),
    [
        ("WARNING", 173, "code_173"),
        ("ERROR", 173, "code_173"),
        ("ERROR", 179, "code_179"),
        ("ALARM", 0, "code_0"),
        ("INFO", 7, "code_7"),
        (None, 396, "code_396"),
    ],
)
def test_statistic_key_with_error_id_is_code(
    notification_type: str | None, error_id: int, expected: str
) -> None:
    """Every notification with an error id (including 0) counts for its code."""
    assert (
        statistic_key(record(notification_type=notification_type, error_id=error_id))
        == expected
    )


@pytest.mark.parametrize("notification_type", ["ERROR", "error"])
def test_statistic_key_error_without_error_id_is_connection_loss(
    notification_type: str,
) -> None:
    """An error without error id is a connection loss (as is_connection_lost)."""
    assert (
        statistic_key(record(notification_type=notification_type))
        == "connection_losses"
    )


@pytest.mark.parametrize("notification_type", ["INFO", "WARNING", "ALARM", None])
def test_statistic_key_non_error_without_error_id_is_other(
    notification_type: str | None,
) -> None:
    """Non-errors without error id go to the 'other' statistic."""
    assert statistic_key(record(notification_type=notification_type)) == "other"


# --- build_statistics ------------------------------------------------------


def as_tuples(rows: list[dict[str, Any]]) -> list[tuple[datetime, float, float]]:
    """Return (start, state, sum) tuples of statistic rows."""
    return [(row["start"], row["state"], row["sum"]) for row in rows]


def test_build_statistics_buckets_by_utc_hour_floor() -> None:
    """Each event lands in the UTC hour it happened in (start = hour floor)."""
    stats = build_statistics(
        [
            record(
                date="2025-01-10T09:05:00+01:00",
                notification_type="ERROR",
                error_id=179,
            )
        ]
    )
    assert as_tuples(stats["code_179"]) == [(utc(2025, 1, 10, 8), 1, 1)]


def test_build_statistics_counts_multiple_events_in_same_hour() -> None:
    """Events in the same hour make one row whose state is their count."""
    stats = build_statistics(
        [
            record(date="2025-01-10T08:00:00+00:00", error_id=173),
            record(date="2025-01-10T08:30:00+00:00", error_id=173),
            record(date="2025-01-10T08:59:59+00:00", error_id=173),
        ]
    )
    assert as_tuples(stats["code_173"]) == [(utc(2025, 1, 10, 8), 3, 3)]


def test_build_statistics_sum_is_cumulative_and_sorted_by_start() -> None:
    """Rows are sorted by start; sum accumulates; empty hours have no row."""
    stats = build_statistics(
        [
            record(date="2025-03-01T10:10:00+00:00", error_id=173),
            record(date="2025-01-10T08:15:00+00:00", error_id=173),
            record(date="2025-02-01T23:59:59+00:00", error_id=173),
            record(date="2025-01-10T08:45:00+00:00", error_id=173),
        ]
    )
    assert as_tuples(stats["code_173"]) == [
        (utc(2025, 1, 10, 8), 2, 2),
        (utc(2025, 2, 1, 23), 1, 3),
        (utc(2025, 3, 1, 10), 1, 4),
    ]


def test_build_statistics_separates_keys() -> None:
    """Codes, connection losses and other notifications are separate series."""
    stats = build_statistics(
        [
            record(error_id=173),
            record(error_id=179, notification_type="ERROR"),
            record(notification_type="ERROR"),
            record(notification_type="INFO"),
        ]
    )
    assert set(stats) == {"code_173", "code_179", "connection_losses", "other"}
    for rows in stats.values():
        assert as_tuples(rows) == [(utc(2025, 1, 10, 8), 1, 1)]


def test_build_statistics_without_records_is_empty() -> None:
    """No records, no statistics."""
    assert build_statistics([]) == {}


# --- Integration: import into the recorder ---------------------------------


async def test_full_history_imported_with_real_timestamps_on_first_refresh(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """At setup the whole cloud history becomes hourly rows at the real hours."""
    await setup_integration(hass, config_entry)

    assert await get_rows(hass, STAT_173) == EXPECTED_173
    assert await get_rows(hass, STAT_179) == EXPECTED_179
    assert await get_rows(hass, STAT_0) == EXPECTED_0
    assert await get_rows(hass, STAT_OTHER) == EXPECTED_OTHER


async def test_statistic_ids_and_metadata_as_specified(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Exactly the expected statistic ids exist, with sum-only external metadata."""
    await setup_integration(hass, config_entry)

    metadata = await get_domain_metadata(hass)
    assert set(metadata) == {STAT_173, STAT_179, STAT_0, STAT_CONNECTION, STAT_OTHER}
    for statistic_id, meta in metadata.items():
        assert meta["source"] == DOMAIN, statistic_id
        assert meta["has_sum"] is True, statistic_id
        assert meta["mean_type"] == recorder_statistics.StatisticMeanType.NONE
        assert meta["unit_of_measurement"] is None, statistic_id
    assert metadata[STAT_173]["name"] == f"{FACILITY_NAME} notifications code 173"
    assert metadata[STAT_0]["name"] == f"{FACILITY_NAME} notifications code 0"
    assert metadata[STAT_CONNECTION]["name"] == f"{FACILITY_NAME} connection losses"
    assert metadata[STAT_OTHER]["name"] == f"{FACILITY_NAME} other notifications"


async def test_connection_losses_have_their_own_statistic(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Errors without error id are counted as connection losses only."""
    await setup_integration(hass, config_entry)

    assert await get_rows(hass, STAT_CONNECTION) == EXPECTED_CONNECTION
    # Not counted in any code statistic, nor in 'other'.
    metadata = await get_domain_metadata(hass)
    assert not any("none" in statistic_id.lower() for statistic_id in metadata)
    assert await get_rows(hass, STAT_173) == EXPECTED_173
    assert await get_rows(hass, STAT_OTHER) == EXPECTED_OTHER


async def test_new_notification_adds_to_the_sum(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """A new notification adds a row at its hour with the sum continued."""
    await setup_integration(hass, config_entry)

    set_notifications(
        mock_froeling,
        [*HISTORY_RAW, raw(3001, "2025-04-01T07:30:00+00:00", "WARNING", 173)],
    )
    await refresh_notifications(hass, config_entry)

    assert await get_rows(hass, STAT_173) == [
        *EXPECTED_173,
        (utc(2025, 4, 1, 7), 1, 4),
    ]
    # Other statistics are unaffected.
    assert await get_rows(hass, STAT_179) == EXPECTED_179


async def test_new_connection_loss_adds_to_connection_statistic_only(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """A new connection loss is counted in the connection loss statistic."""
    await setup_integration(hass, config_entry)

    set_notifications(
        mock_froeling,
        [*HISTORY_RAW, raw(3002, "2025-04-02T00:05:00+00:00", "ERROR", None)],
    )
    await refresh_notifications(hass, config_entry)

    assert await get_rows(hass, STAT_CONNECTION) == [
        *EXPECTED_CONNECTION,
        (utc(2025, 4, 2, 0), 1, 3),
    ]
    assert await get_rows(hass, STAT_OTHER) == EXPECTED_OTHER


async def test_history_is_persisted_in_store(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Every seen notification is stored with UTC date, facility, type, code."""
    await setup_integration(hass, config_entry)
    await flush_delayed_save(hass)

    stored = hass_storage[store_key(config_entry)]
    assert stored["version"] == 1
    notifications = stored["data"]["notifications"]
    assert set(notifications) == {str(n["id"]) for n in HISTORY_RAW}
    entry_2003 = notifications["2003"]
    assert datetime.fromisoformat(entry_2003["date"]) == utc(2025, 1, 10, 8, 5)
    assert datetime.fromisoformat(entry_2003["date"]).utcoffset() == timedelta(0)
    assert entry_2003["facility_id"] == FACILITY_ID
    assert entry_2003["type"] == "ERROR"
    assert entry_2003["error_id"] == 179
    assert notifications["2005"]["error_id"] is None


async def test_history_does_not_shrink_when_cloud_drops_notifications(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Notifications missing from later responses stay in store and statistics."""
    await setup_integration(hass, config_entry)

    # The cloud cleaned up everything except the newest notification.
    set_notifications(mock_froeling, [HISTORY_RAW[-1]])
    await refresh_notifications(hass, config_entry)
    await flush_delayed_save(hass)

    notifications = hass_storage[store_key(config_entry)]["data"]["notifications"]
    assert set(notifications) == {str(n["id"]) for n in HISTORY_RAW}
    assert await get_rows(hass, STAT_173) == EXPECTED_173
    assert await get_rows(hass, STAT_CONNECTION) == EXPECTED_CONNECTION


async def test_stored_history_survives_restart(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Notifications only known from the store are imported after a restart."""
    hass_storage[store_key(config_entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": store_key(config_entry),
        "data": {
            "notifications": {
                "1": {
                    "date": "2023-06-01T05:40:00+00:00",
                    "facility_id": FACILITY_ID,
                    "type": "WARNING",
                    "error_id": 173,
                },
            },
            "descriptions": {"173": ASH_BOX_FULL},
        },
    }

    await setup_integration(hass, config_entry)

    assert await get_rows(hass, STAT_173) == [
        (utc(2023, 6, 1, 5), 1, 1),
        (utc(2025, 1, 10, 8), 2, 3),
        (utc(2025, 2, 1, 23), 1, 4),
    ]
    metadata = await get_domain_metadata(hass)
    assert (
        metadata[STAT_173]["name"]
        == f"{FACILITY_NAME} notifications code 173 – {ASH_BOX_FULL}"
    )


async def test_description_appears_in_name_once_body_is_known(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """The statistic name gets the parsed description once a body is fetched."""
    await setup_integration(hass, config_entry)
    metadata = await get_domain_metadata(hass)
    assert metadata[STAT_173]["name"] == f"{FACILITY_NAME} notifications code 173"

    mock_froeling.details_raw[3001] = {"id": 3001, "body": BODY_DE_173}
    set_notifications(
        mock_froeling,
        [*HISTORY_RAW, raw(3001, "2025-04-01T07:30:00+00:00", "WARNING", 173)],
    )
    await refresh_notifications(hass, config_entry)

    metadata = await get_domain_metadata(hass)
    assert (
        metadata[STAT_173]["name"]
        == f"{FACILITY_NAME} notifications code 173 – {ASH_BOX_FULL}"
    )
    # Codes without known body keep the plain name.
    assert metadata[STAT_0]["name"] == f"{FACILITY_NAME} notifications code 0"


async def test_description_fetched_opportunistically_for_old_codes(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """A code without description gets one body fetched, even if not latest."""
    # 2003 is the only notification with code 179 and neither new nor latest.
    mock_froeling.details_raw[2003] = {"id": 2003, "body": BODY_DE_179}

    await setup_integration(hass, config_entry)
    # The first refresh spends its request budget on the recent notifications.
    await refresh_notifications(hass, config_entry)

    metadata = await get_domain_metadata(hass)
    assert (
        metadata[STAT_179]["name"]
        == f"{FACILITY_NAME} notifications code 179 – {ASH_BOX_REMOVED}"
    )


# --- Robustness ------------------------------------------------------------


async def test_without_recorder_setup_works_and_nothing_is_imported(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    mock_import: MagicMock,
) -> None:
    """Without recorder the integration works and skips the import silently."""
    assert "recorder" not in hass.config.components

    await setup_integration(hass, config_entry)
    set_notifications(
        mock_froeling,
        [*HISTORY_RAW, raw(3001, "2025-04-01T07:30:00+00:00", "WARNING", 173)],
    )
    await refresh_notifications(hass, config_entry)

    assert config_entry.state is ConfigEntryState.LOADED
    assert config_entry.runtime_data.notifications.last_update_success
    for entity_id in NOTIFICATION_ENTITIES:
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE, entity_id
    mock_import.assert_not_called()


async def test_import_failure_does_not_make_entities_unavailable(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    mock_import: MagicMock,
) -> None:
    """An exception while importing statistics never fails the refresh."""
    mock_import.side_effect = HomeAssistantError("import failed")

    await setup_integration(hass, config_entry)
    assert config_entry.state is ConfigEntryState.LOADED
    assert mock_import.called

    set_notifications(
        mock_froeling,
        [
            *HISTORY_RAW,
            raw(
                3001,
                "2025-04-01T07:30:00+00:00",
                "WARNING",
                173,
                subject="Neue synthetische Meldung",
            ),
        ],
    )
    await refresh_notifications(hass, config_entry)

    assert config_entry.runtime_data.notifications.last_update_success
    for entity_id in NOTIFICATION_ENTITIES:
        assert hass.states.get(entity_id).state != STATE_UNAVAILABLE, entity_id
    assert hass.states.get(LAST_SENSOR).state == "Neue synthetische Meldung"


async def test_remove_entry_deletes_history_store(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Removing the config entry deletes its notification history file."""
    hass_storage[store_key(config_entry)] = {
        "version": 1,
        "minor_version": 1,
        "key": store_key(config_entry),
        "data": {"notifications": {}, "descriptions": {}},
    }
    await setup_integration(hass, config_entry)

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    assert store_key(config_entry) not in hass_storage


# --- Review follow-ups -----------------------------------------------------


async def test_unparsable_description_is_fetched_only_once_per_code(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Bodies without parsable description do not cause a request every poll."""
    # No details configured: every body is empty, no description can be parsed.
    await setup_integration(hass, config_entry)
    # The first refreshes fetch the recent notifications and try each code once.
    await refresh_notifications(hass, config_entry)
    calls_after_setup = mock_froeling.get_notification.await_count

    for _ in range(3):
        await refresh_notifications(hass, config_entry)

    assert mock_froeling.get_notification.await_count == calls_after_setup


async def test_unload_writes_pending_history_so_remove_deletes_it(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A delayed save pending at removal cannot recreate the history file."""
    await setup_integration(hass, config_entry)
    set_notifications(
        mock_froeling,
        [*HISTORY_RAW, raw(3001, "2025-04-01T07:30:00+00:00", "WARNING", 173)],
    )
    await refresh_notifications(hass, config_entry)  # schedules a delayed save

    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()
    # Repeated saves push the delayed write back; advance well past all of them.
    for seconds in (30, 120):
        freezer.tick(timedelta(seconds=seconds))
        async_fire_time_changed(hass)
        await hass.async_block_till_done()

    assert store_key(config_entry) not in hass_storage


async def test_old_home_assistant_without_mean_type_skips_import(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    mock_import: MagicMock,
) -> None:
    """On Home Assistant < 2025.4 the statistics are skipped, the rest works."""
    with patch.object(notification_history_module, "StatisticMeanType", None):
        await setup_integration(hass, config_entry)

    mock_import.assert_not_called()
    assert hass.states.get(LAST_SENSOR).state != STATE_UNAVAILABLE


async def test_changed_description_replaces_the_old_one(hass: HomeAssistant) -> None:
    """A different description (e.g. after a language change) replaces the old."""
    history = notification_history_module.NotificationHistory(hass, "entry")

    assert history.set_description(173, ASH_BOX_FULL)
    assert not history.set_description(173, ASH_BOX_FULL)
    assert history.set_description(173, "Ash box full, please empty")
    assert history.descriptions["173"] == "Ash box full, please empty"


async def test_descriptions_beyond_request_budget_are_fetched_later(
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
) -> None:
    """Codes not fetched due to the per-refresh budget are tried in later refreshes."""
    many = [
        raw(5000 + i, f"2025-05-{i + 1:02d}T08:00:00+00:00", "WARNING", 500 + i)
        for i in range(8)
    ]
    for i in range(8):
        mock_froeling.details_raw[5000 + i] = {
            "id": 5000 + i,
            "body": f"Fehler-ID: {500 + i} Beschreibung: Text {500 + i} Datum: 1.5.2025",
        }
    set_notifications(mock_froeling, many)

    await setup_integration(hass, config_entry)
    for _ in range(3):
        await refresh_notifications(hass, config_entry)

    descriptions = config_entry.runtime_data.notifications.history.descriptions
    assert descriptions == {str(500 + i): f"Text {500 + i}" for i in range(8)}


async def test_differing_texts_of_one_code_do_not_reimport_every_refresh(
    recorder_mock: Recorder,
    hass: HomeAssistant,
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    mock_import: MagicMock,
) -> None:
    """The newest text of a code wins once; later refreshes change nothing."""
    old = raw(6000, "2025-05-01T08:00:00+00:00", "WARNING", 173)
    new = raw(6001, "2025-06-01T08:00:00+00:00", "WARNING", 173)
    mock_froeling.details_raw[6000] = {"id": 6000, "body": BODY_DE_173}
    mock_froeling.details_raw[6001] = {"id": 6001, "body": BODY_EN_173}
    set_notifications(mock_froeling, [])
    await setup_integration(hass, config_entry)
    set_notifications(mock_froeling, [old, new])
    await refresh_notifications(hass, config_entry)  # both new: both bodies fetched
    coordinator = config_entry.runtime_data.notifications
    assert mock_froeling.get_notification.await_count >= 2

    assert coordinator.history.descriptions["173"] == "Ash box full, please empty"
    imports = mock_import.call_count
    for _ in range(3):
        await refresh_notifications(hass, config_entry)

    assert mock_import.call_count == imports  # nothing changed, nothing re-imported

    assert coordinator.history.descriptions["173"] == "Ash box full, please empty"


async def test_no_history_save_after_unload(
    hass: HomeAssistant,
    hass_storage: dict[str, Any],
    config_entry: MockConfigEntry,
    mock_froeling: MagicMock,
    freezer: FrozenDateTimeFactory,
) -> None:
    """A save requested after unload (late refresh) cannot recreate the file."""
    await setup_integration(hass, config_entry)
    history = config_entry.runtime_data.notifications.history
    assert await hass.config_entries.async_remove(config_entry.entry_id)
    await hass.async_block_till_done()

    history.async_save()  # e.g. from a refresh that was still running
    freezer.tick(timedelta(seconds=60))
    async_fire_time_changed(hass)
    await hass.async_block_till_done()

    assert store_key(config_entry) not in hass_storage
