"""Tests for the device model of a facility."""

from __future__ import annotations

from collections.abc import Generator
from typing import Any
from unittest.mock import AsyncMock, MagicMock, patch

import pytest
from homeassistant.const import CONF_LANGUAGE, CONF_PASSWORD, CONF_TOKEN, CONF_USERNAME
from homeassistant.core import HomeAssistant
from homeassistant.helpers import device_registry as dr
from pytest_homeassistant_custom_component.common import MockConfigEntry

from custom_components.froeling_connect.const import CONF_SEND_CHANGES, DOMAIN

FACILITY_ID = 12345


@pytest.fixture(autouse=True)
def auto_enable_custom_integrations(enable_custom_integrations: None) -> None:
    """Enable loading of custom integrations in all tests."""


def make_facility(protocol_3200_info: Any) -> MagicMock:
    """Return a facility as the library returns it."""
    facility = MagicMock()
    facility.facility_id = FACILITY_ID
    facility.name = "Testanlage"
    facility.facility_generation = "GEN_3200"
    facility.equipment_number = 1
    facility.protocol_3200_info = protocol_3200_info
    facility.get_components = AsyncMock(return_value=[])
    return facility


@pytest.fixture
def facility() -> MagicMock:
    """Return the facility of the mocked account (overridden per test)."""
    return make_facility({"productType": "T4e 30", "operationHours": "6788"})


@pytest.fixture
def mock_froeling(facility: MagicMock) -> Generator[MagicMock]:
    """Patch the Froeling client of the coordinator."""
    client = MagicMock()
    client.get_facilities = AsyncMock(return_value=[facility])
    with patch(
        "custom_components.froeling_connect.coordinator.Froeling",
        return_value=client,
    ):
        yield client


async def setup_and_get_model(hass: HomeAssistant) -> str | None:
    """Set up the integration and return the model of the facility device."""
    entry = MockConfigEntry(
        domain=DOMAIN,
        title="user@example.invalid",
        unique_id="1",
        data={
            CONF_USERNAME: "user@example.invalid",
            CONF_PASSWORD: "fake-password",
            CONF_TOKEN: "fake-token",
            CONF_LANGUAGE: "en",
            CONF_SEND_CHANGES: False,
            "user_id": 1,
        },
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    devices = [
        d
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), entry.entry_id)
        if (DOMAIN, "facility", FACILITY_ID) in d.identifiers
    ]
    assert len(devices) == 1
    device = devices[0]
    return device.model


@pytest.mark.usefixtures("mock_froeling")
async def test_model_is_product_type(hass: HomeAssistant) -> None:
    """The boiler type from protocol3200Info is the device model."""
    assert await setup_and_get_model(hass) == "T4e 30"


@pytest.mark.parametrize(
    "info",
    [None, {}, {"productType": ""}, {"productType": "  "}, {"productType": 30}, "x"],
)
async def test_model_falls_back_without_product_type(
    hass: HomeAssistant, facility: MagicMock, mock_froeling: MagicMock, info: Any
) -> None:
    """Without a usable product type the previous model is kept."""
    facility.protocol_3200_info = info

    assert await setup_and_get_model(hass) == "Testanlage GEN_3200"


@pytest.mark.usefixtures("mock_froeling")
async def test_product_type_is_stripped(
    hass: HomeAssistant, facility: MagicMock
) -> None:
    """Surrounding whitespace is removed."""
    facility.protocol_3200_info = {"productType": " T4e 30 "}

    assert await setup_and_get_model(hass) == "T4e 30"
