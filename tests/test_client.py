import asyncio
from unittest.mock import Mock

import pytest
from bleak import BleakClient

from togrill_bluetooth.client import Client
from togrill_bluetooth.packets import (
    PacketA0Notify,
    PacketA1Notify,
    PacketA8Notify,
    PacketA8Write,
    PacketUnknown,
)


def test_client_notify():
    mock_ble_client = Mock(spec_set=BleakClient)

    callback = Mock()
    packet = PacketUnknown(0, b"")

    client = Client(mock_ble_client, callback)
    client.notify_callbacks(packet)

    callback.assert_called_once_with(packet)


def _respond_with(client: Client, packet):
    """Let the device answer the next write with a packet."""

    async def _write_gatt_char(*args, **kwargs):
        asyncio.get_running_loop().call_soon(client.notify_callbacks, packet)

    client.bleak_client.write_gatt_char.side_effect = _write_gatt_char


def test_client_write():
    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        response = PacketA8Notify(probe=1, alarm_type=None)
        _respond_with(client, response)

        assert await client.write(PacketA8Write(probe=1)) is response
        assert client._notify_callbacks == []

    asyncio.run(_test())


def test_client_write_without_timeout():
    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        response = PacketA8Notify(probe=1, alarm_type=None)
        _respond_with(client, response)

        assert await client.write(PacketA8Write(probe=1), timeout=None) is response

    asyncio.run(_test())


def test_client_write_no_response():
    """A device that never answers must not block the caller forever."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)

        with pytest.raises(TimeoutError):
            await client.write(PacketA8Write(probe=1), timeout=0.01)
        assert client._notify_callbacks == []

    asyncio.run(_test())


def test_client_read():
    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        response = PacketA1Notify(temperatures=[20.0, None])
        _respond_with(client, response)

        assert await client.read(PacketA1Notify) is response
        assert client._notify_callbacks == []

    asyncio.run(_test())


def test_client_read_no_response():
    """A device that never answers must not block the caller forever."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)

        with pytest.raises(TimeoutError):
            await client.read(PacketA0Notify, timeout=0.01)
        assert client._notify_callbacks == []

    asyncio.run(_test())


def test_client_write_stalled():
    """A write that the connection never completes must time out as well."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)

        async def _write_gatt_char(*args, **kwargs):
            await asyncio.Event().wait()

        client.bleak_client.write_gatt_char.side_effect = _write_gatt_char

        with pytest.raises(TimeoutError):
            await client.write(PacketA8Write(probe=1), timeout=0.01)

    asyncio.run(_test())
