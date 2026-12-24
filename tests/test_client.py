import asyncio
from unittest.mock import Mock

import pytest
from bleak import BleakClient

from togrill_bluetooth.client import Client
from togrill_bluetooth.exceptions import WriteFailed
from togrill_bluetooth.packets import (
    PacketA0Notify,
    PacketA1Notify,
    PacketA5NotifyAck,
    PacketA5Write,
    PacketA6Write,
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


def _respond_with(client: Client, *packets):
    """Let the device answer the next write with packets, in this order."""

    async def _write_gatt_char(*args, **kwargs):
        for packet in packets:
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


def test_client_write_other_packet_first():
    """A packet of another type, like a temperature update, is not the response."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        response = PacketA8Notify(probe=1, alarm_type=None)
        _respond_with(client, PacketA1Notify(temperatures=[20.0, None]), response)

        assert await client.write(PacketA8Write(probe=1)) is response

    asyncio.run(_test())


def test_client_write_acknowledged():
    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        response = PacketA5NotifyAck(data=1)
        _respond_with(client, response)

        assert await client.write(PacketA5Write()) is response

    asyncio.run(_test())


def test_client_write_rejected():
    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        _respond_with(client, PacketA5NotifyAck(data=0))

        with pytest.raises(WriteFailed):
            await client.write(PacketA5Write())

    asyncio.run(_test())


def test_client_write_unknown_response():
    """A response without a packet class of its own still completes the write."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        response = PacketUnknown(PacketA6Write.type, b"\x01")
        _respond_with(client, response)

        assert await client.write(PacketA6Write(alarm_interval=5)) is response

    asyncio.run(_test())


def test_client_write_late_response():
    """The late response to a write that timed out does not complete another write."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)

        with pytest.raises(TimeoutError):
            await client.write(PacketA8Write(probe=1), timeout=0.01)

        response = PacketUnknown(PacketA6Write.type, b"\x01")
        _respond_with(client, PacketA8Notify(probe=1, alarm_type=None), response)

        assert await client.write(PacketA6Write(alarm_interval=5)) is response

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


@pytest.mark.parametrize(
    ("call", "response"),
    [
        pytest.param(
            lambda client: client.write(PacketA8Write(probe=1)),
            PacketA8Notify(probe=1, alarm_type=None),
            id="write",
        ),
        pytest.param(
            lambda client: client.read(PacketA1Notify),
            PacketA1Notify(temperatures=[20.0, None]),
            id="read",
        ),
    ],
)
def test_client_cancelled(call, response):
    """A cancelled call stops waiting, also when its response still arrives."""

    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)
        task = asyncio.ensure_future(call(client))
        await asyncio.sleep(0)

        task.cancel()
        # The response arrives before the task has handled the cancellation
        client.notify_callbacks(response)

        with pytest.raises(asyncio.CancelledError):
            await task
        assert client._notify_callbacks == []

    asyncio.run(_test())


def test_client_write_cancelled_while_writing():
    async def _test():
        client = Client(Mock(spec_set=BleakClient), None)

        async def _write_gatt_char(*args, **kwargs):
            await asyncio.Event().wait()

        client.bleak_client.write_gatt_char.side_effect = _write_gatt_char
        task = asyncio.ensure_future(client.write(PacketA8Write(probe=1)))
        await asyncio.sleep(0)

        task.cancel()

        with pytest.raises(asyncio.CancelledError):
            await task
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
