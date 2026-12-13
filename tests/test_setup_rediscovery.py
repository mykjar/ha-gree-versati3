"""Tests that a pump found at a new address is remembered by Home Assistant."""

from __future__ import annotations

import functools
from collections.abc import Iterator

import pytest
from pytest_homeassistant_custom_component.common import MockConfigEntry

from homeassistant.config_entries import ConfigEntryState
from homeassistant.core import HomeAssistant

from custom_components.gree_versati.client import GreeVersatiProtocolClient
from custom_components.gree_versati.constants import (
    DATA_CLIENT,
    DATA_ENTRIES,
    DOMAIN,
)

from .fake_pump import DEVICE_ID, KEY, MOVED_IP, PUMP_IP, PUMP_PORT, WirePump

PUMP_VALUES = {"HeWatOutTemSet": 35, "Pow": 1, "Mod": 4, "AllErr": 0, "TemUn": 0}


@pytest.fixture
def pump() -> Iterator[WirePump]:
    """A fake pump on the wire that every client the integration makes talks to."""
    pump = WirePump(values=PUMP_VALUES)
    wired = functools.partial(
        GreeVersatiProtocolClient, socket_factory=pump.socket, rediscovery_backoff=0
    )
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr("custom_components.gree_versati.GreeVersatiProtocolClient", wired)
        yield pump


def make_entry(hass: HomeAssistant) -> MockConfigEntry:
    entry = MockConfigEntry(
        domain=DOMAIN,
        unique_id=DEVICE_ID,
        data={
            "host": PUMP_IP,
            "port": PUMP_PORT,
            "device_id": DEVICE_ID,
            "key": KEY,
            "timeout": 0.05,
        },
    )
    entry.add_to_hass(hass)
    return entry


def client_of(hass: HomeAssistant, entry: MockConfigEntry) -> GreeVersatiProtocolClient:
    return hass.data[DOMAIN][DATA_ENTRIES][entry.entry_id][DATA_CLIENT]


async def test_setup_finds_a_pump_that_moved_and_saves_its_address(
    hass: HomeAssistant, pump: WirePump
) -> None:
    pump.ip = MOVED_IP
    entry = make_entry(hass)

    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()

    assert entry.state is ConfigEntryState.LOADED
    assert entry.data["host"] == MOVED_IP


async def test_a_pump_that_moves_while_running_is_saved_without_a_reload(
    hass: HomeAssistant, pump: WirePump
) -> None:
    entry = make_entry(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done()
    client = client_of(hass, entry)
    pump.ip = MOVED_IP

    coordinator = hass.data[DOMAIN][DATA_ENTRIES][entry.entry_id]["coordinator"]
    await coordinator.async_refresh()
    await hass.async_block_till_done()

    assert coordinator.last_update_success
    assert entry.data["host"] == MOVED_IP
    # Same client: the entry was not reloaded for a change it already made.
    assert client_of(hass, entry) is client
