"""Tests for finding the pump again after its address changes."""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Any

import pytest

from custom_components.gree_versati.client import (
    GreeVersatiClientError,
    GreeVersatiProtocolClient,
)

from .fake_pump import (
    DEVICE_ID,
    FOREIGN_IP,
    KEY,
    MOVED_IP,
    OTHER_DEVICE_ID,
    PUMP_IP,
    PUMP_PORT,
    WirePump,
    plaintext,
    scan_reply,
)

PUMP_VALUES = {"HeWatOutTemSet": 30, "Pow": 1}


class Clock:
    """A monotonic clock the test moves by hand."""

    def __init__(self) -> None:
        self.now = 1000.0

    def __call__(self) -> float:
        return self.now


def make_client(
    pump: WirePump,
    *,
    moves: list[str] | None = None,
    clock: Clock | None = None,
    backoff: float = 300,
) -> GreeVersatiProtocolClient:
    return GreeVersatiProtocolClient(
        host=PUMP_IP,
        port=PUMP_PORT,
        device_id=DEVICE_ID,
        key=KEY,
        timeout=0.05,
        retries=0,
        socket_factory=pump.socket,
        on_host_change=None if moves is None else moves.append,
        rediscovery_backoff=backoff,
        clock=clock or Clock(),
    )


Operation = Callable[[GreeVersatiProtocolClient], Awaitable[Any]]


async def read(client: GreeVersatiProtocolClient) -> Any:
    return await client.async_get(["HeWatOutTemSet", "Pow"])


async def write(client: GreeVersatiProtocolClient) -> Any:
    return await client.async_set({"HeWatOutTemSet": 28})


READ_AND_WRITE = pytest.mark.parametrize("operation", [read, write], ids=["read", "write"])


async def test_a_read_finds_a_pump_that_moved_and_reports_its_new_address() -> None:
    pump = WirePump(values=PUMP_VALUES, ip=MOVED_IP)
    moves: list[str] = []
    client = make_client(pump, moves=moves)

    values = await read(client)

    assert values == {"HeWatOutTemSet": 30, "Pow": 1}
    assert client.host == MOVED_IP
    assert moves == [MOVED_IP]


async def test_a_write_reaches_a_pump_that_moved() -> None:
    pump = WirePump(values=PUMP_VALUES, ip=MOVED_IP)
    moves: list[str] = []

    await write(make_client(pump, moves=moves))

    assert pump.values["HeWatOutTemSet"] == 28
    assert moves == [MOVED_IP]


async def test_a_pump_that_moves_after_working_is_found_again() -> None:
    pump = WirePump(values=PUMP_VALUES)
    moves: list[str] = []
    client = make_client(pump, moves=moves)
    await read(client)
    pump.ip = MOVED_IP

    assert await read(client) == {"HeWatOutTemSet": 30, "Pow": 1}
    assert moves == [MOVED_IP]


async def test_the_pump_is_known_by_the_sealed_mac_when_the_envelope_is_blank() -> None:
    pump = WirePump(values=PUMP_VALUES, ip=MOVED_IP)
    pump.cid_in_scan_reply = False
    client = make_client(pump)

    await read(client)

    assert client.host == MOVED_IP


async def test_other_devices_answering_the_scan_are_ignored() -> None:
    pump = WirePump(values=PUMP_VALUES, ip=MOVED_IP)
    pump.neighbours = [
        (scan_reply(OTHER_DEVICE_ID), (FOREIGN_IP, PUMP_PORT)),
        (scan_reply(OTHER_DEVICE_ID, cid_in_envelope=False), ("192.0.2.98", PUMP_PORT)),
        (plaintext({"t": "dev"}), ("192.0.2.97", PUMP_PORT)),
        (b"not json", ("192.0.2.96", PUMP_PORT)),
    ]
    client = make_client(pump)

    await read(client)

    assert client.host == MOVED_IP


async def test_an_impostor_claiming_the_pumps_id_is_not_adopted() -> None:
    # It answers the scan, but can't answer in the pump's key: the client keeps
    # the address it was given and reports nothing.
    pump = WirePump(values=PUMP_VALUES)
    pump.silent = True
    pump.neighbours = [(scan_reply(DEVICE_ID), (FOREIGN_IP, PUMP_PORT))]
    moves: list[str] = []
    client = make_client(pump, moves=moves)

    with pytest.raises(GreeVersatiClientError):
        await read(client)

    assert client.host == PUMP_IP
    assert moves == []


@READ_AND_WRITE
async def test_a_pump_that_is_off_is_scanned_for_at_most_once_per_backoff(
    operation: Operation,
) -> None:
    pump = WirePump(values=PUMP_VALUES)
    pump.silent = True
    clock = Clock()
    client = make_client(pump, clock=clock, backoff=300)

    for _ in range(3):
        with pytest.raises(GreeVersatiClientError):
            await operation(client)
    assert pump.scans == 1

    clock.now += 300
    with pytest.raises(GreeVersatiClientError):
        await operation(client)
    assert pump.scans == 2


async def test_a_pump_that_answers_is_never_scanned_for() -> None:
    pump = WirePump(values=PUMP_VALUES)
    client = make_client(pump)

    await read(client)
    await write(client)

    assert pump.scans == 0


async def test_a_pump_that_answers_with_an_error_is_not_scanned_for() -> None:
    # It's there and talking: moving elsewhere wouldn't help.
    pump = WirePump(values=PUMP_VALUES)
    pump.write_status = 500

    with pytest.raises(GreeVersatiClientError):
        await write(make_client(pump))

    assert pump.scans == 0


async def test_a_pump_found_at_its_own_address_is_not_reported_as_moved() -> None:
    # It answers scans but not requests: asking it again changes nothing.
    pump = WirePump(values=PUMP_VALUES)
    pump.understands = lambda request: False
    moves: list[str] = []
    client = make_client(pump, moves=moves)

    with pytest.raises(GreeVersatiClientError):
        await read(client)

    assert pump.scans == 1
    assert moves == []
    assert client.host == PUMP_IP
