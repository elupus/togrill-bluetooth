from __future__ import annotations

import asyncio
import logging
from asyncio import Future
from collections.abc import Callable
from typing import TypeVar

from bleak import BleakClient
from bleak.backends.characteristic import BleakGATTCharacteristic
from bleak.backends.device import BLEDevice
from bleak_retry_connector import establish_connection

from .const import MainService
from .exceptions import DecodeError, WriteFailed
from .packets import Packet, PacketNotify, PacketNotifyAck, PacketWrite
from .services import NotifyCharacteristic, WriteCharacteristic

_LOGGER = logging.getLogger(__name__)

_PacketNotifyType = TypeVar("_PacketNotifyType", bound=PacketNotify)

DEFAULT_TIMEOUT = 10.0
"""Seconds that a write or read waits for the device to respond."""


class Client:
    def __init__(
        self,
        client: BleakClient,
        notify_callback: Callable[[Packet], None] | None,
        model: str | None = None,
    ) -> None:
        self.bleak_client = client
        self.model = model
        """Advertised name of the device, which selects some packet layouts."""
        self._notify_callbacks = []
        if notify_callback:
            self._notify_callbacks.append(notify_callback)

    @property
    def is_connected(self) -> bool:
        return self.bleak_client.is_connected

    def notify_callbacks(self, packet: Packet):
        for callback in self._notify_callbacks:
            callback(packet)

    async def _start_notify(self):
        def notify_data(char_specifier: BleakGATTCharacteristic, data: bytearray):
            try:
                packet_data = NotifyCharacteristic.decode(data)
                packet = PacketNotify.decode(packet_data, self.model)
                _LOGGER.debug("Notify: %s", packet)
            except DecodeError as exc:
                _LOGGER.error("Failed to decode: %s with error %s", data, exc)
            self.notify_callbacks(packet)

        await self.bleak_client.start_notify(MainService.notify.uuid, notify_data)

    @staticmethod
    async def connect(
        device: BLEDevice,
        notify_callback: Callable[[Packet], None] | None = None,
        disconnected_callback: Callable[[], None] | None = None,
    ) -> Client:
        def _disconnected_callback(client: BleakClient):
            _LOGGER.info("Device disconnected %s", client.address)
            if disconnected_callback:
                disconnected_callback()

        bleak_client = await establish_connection(
            BleakClient,
            device=device,
            name="ToGrill Connection",
            disconnected_callback=_disconnected_callback,
        )
        try:
            client = Client(bleak_client, notify_callback, device.name)
            await client._start_notify()
        except Exception:
            await bleak_client.disconnect()
            raise
        return client

    async def disconnect(self) -> None:
        await self.bleak_client.disconnect()

    async def request(self, packet: type[PacketNotify]) -> None:
        await self.bleak_client.write_gatt_char(
            MainService.write.uuid, WriteCharacteristic.encode(packet.request()), False
        )

    async def write(
        self, packet: PacketWrite, timeout: float | None = DEFAULT_TIMEOUT
    ) -> PacketNotify:
        """Write a packet and return the response of the device.

        :param timeout: Seconds to wait for the response, or None to wait forever.
        :raises TimeoutError: The device did not respond in time, for example
            because the connection was lost. A response that still arrives
            later can then complete another write of the same packet type, so
            connect again to be sure.
        """
        result_future = Future[PacketNotify]()

        def _callback(packet_notify: Packet):
            if not isinstance(packet_notify, PacketNotify):
                return

            if packet_notify.type != packet.type:
                return

            if result_future.cancelled() or result_future.done():
                return

            result_future.set_result(packet_notify)

        self._notify_callbacks.append(_callback)
        try:
            async with asyncio.timeout(timeout):
                await self.bleak_client.write_gatt_char(
                    MainService.write.uuid, WriteCharacteristic.encode(packet.encode()), False
                )
                response = await result_future
        finally:
            self._notify_callbacks.remove(_callback)

        # Raised here and not set on the future, because a cancelled write never retrieves it
        if isinstance(response, PacketNotifyAck) and response.data == 0:
            raise WriteFailed("Failed to write data")
        return response

    async def read(
        self, packet_type: type[_PacketNotifyType], timeout: float | None = DEFAULT_TIMEOUT
    ) -> _PacketNotifyType:
        """Request a packet and return it.

        :param timeout: Seconds to wait for the packet, or None to wait forever.
        :raises TimeoutError: The device did not respond in time, for example
            because the connection was lost. A packet that still arrives
            later can then complete another read of the same packet type, so
            connect again to be sure.
        """
        result = Future[packet_type]()

        def _callback(packet: Packet):
            if isinstance(packet, packet_type):
                if not result.cancelled() and not result.done():
                    result.set_result(packet)

        self._notify_callbacks.append(_callback)
        try:
            async with asyncio.timeout(timeout):
                await self.request(packet_type)
                return await result
        finally:
            self._notify_callbacks.remove(_callback)
