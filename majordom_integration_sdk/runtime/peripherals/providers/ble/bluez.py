"""The host's Bluetooth adapters as ble/bluez sources of the router, through bleak (BlueZ on Linux, the OS's own
stack elsewhere), and pairing through BlueZ with an agent of our own, scoped to the one device being paired.

LE Secure Connections "Just Works" still asks the host to confirm (the kernel's confirm hint), and bluetoothd turns that
into an agent call: without an agent the pairing fails ("Numeric comparison failed"), and bleak registers none. So the
pairing is started from a D-Bus connection that holds an `org.bluez.Agent1` (bluetoothd asks the agent of whoever called
`Pair`): it confirms only that device, and goes away with the connection.
"""

import asyncio
import contextlib
import itertools
import logging
import sys
from collections.abc import Callable
from time import monotonic
from typing import Any

from bleak import BleakClient, BleakScanner
from bleak.args.bluez import OrPattern
from bleak.assigned_numbers import AdvertisementDataType
from bleak.backends.device import BLEDevice
from bleak.backends.scanner import AdvertisementData
from bleak.exc import BleakError

from majordom_integration_sdk.capabilities.ble import (
    BLEConnection,
    BLEPairingError,
    GattCharacteristic,
    GattService,
    OnAdvertisement,
)

logger = logging.getLogger(__name__)

AGENT_PATH = "/io/majordom/pairing_agent"
REJECTED = "org.bluez.Error.Rejected"
_agents = itertools.count()

Answer = tuple[str, list[Any]] | str  # (signature, body) to return, or the name of the error to raise

# A passive scan that heard no one this long is deaf: a Pi 4's BCM43455 under BlueZ 5.82 hears nothing through it
# (2026-12-15), and every restart of it tore the advertisement monitor down, which crashed that bluetoothd. Under the
# router's first silence (60 s, counted from just before the scan starts), so its first restart already falls back.
_PASSIVE_DEAF_SEC = 45.0


def agent_answer(member: str, body: list[Any], device_path: str) -> Answer:
    """What the agent answers bluetoothd's ``member`` call; anything not about ``device_path`` is refused."""
    if member in ("Release", "Cancel"):
        return "", []
    if not body or body[0] != device_path:
        return REJECTED
    if member in ("RequestAuthorization", "RequestConfirmation"):  # Just Works: nothing to compare without a display
        return "", []
    return REJECTED  # passkeys and PIN codes (BR/EDR), service authorization, displays we don't have


async def _offload_features(adapter: str) -> list[str]:
    """The passive-scan filtering the controller does itself (BlueZ's AdvertisementMonitorManager1.SupportedFeatures,
    e.g. controller-patterns); none: BlueZ filters in software."""
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    try:
        reply = await bus.call(
            Message(
                destination="org.bluez",
                path=f"/org/bluez/{adapter}",
                interface="org.freedesktop.DBus.Properties",
                member="Get",
                signature="ss",
                body=["org.bluez.AdvertisementMonitorManager1", "SupportedFeatures"],
            )
        )
    finally:
        bus.disconnect()
    if reply is None or reply.message_type == MessageType.ERROR:
        raise ConnectionError(reply.body if reply else "no reply")
    return list(reply.body[0].value)


def device_path(adapter: str, address: str) -> str:
    return f"/org/bluez/{adapter}/dev_{address.upper().replace(':', '_')}"


async def pair_through_agent(adapter: str, address: str):
    """Pairs the connected device ``address`` on ``adapter`` (hci0, …); raises `ConnectionError` with BlueZ's error."""
    # bleak's BlueZ backend brings dbus-fast, on Linux only
    from dbus_fast import BusType, Message, MessageType
    from dbus_fast.aio import MessageBus

    path, agent = device_path(adapter, address), f"{AGENT_PATH}{next(_agents)}"

    def on_message(message: Message) -> Message | None:
        if message.message_type != MessageType.METHOD_CALL or message.path != agent:
            return None
        answer = agent_answer(message.member or "", list(message.body), path)
        if isinstance(answer, str):
            return Message.new_error(message, answer, "Not the device being paired")
        return Message.new_method_return(message, *answer)

    async def call(message: Message):
        reply = await bus.call(message)
        if reply is not None and reply.message_type == MessageType.ERROR:
            raise ConnectionError(f"{reply.error_name}: {' '.join(map(str, reply.body))}".strip(": "))

    bus = await MessageBus(bus_type=BusType.SYSTEM).connect()
    bus.add_message_handler(on_message)
    try:
        manager = {"destination": "org.bluez", "path": "/org/bluez", "interface": "org.bluez.AgentManager1"}
        await call(Message(**manager, member="RegisterAgent", signature="os", body=[agent, "NoInputNoOutput"]))
        try:
            await call(Message(destination="org.bluez", path=path, interface="org.bluez.Device1", member="Pair"))
        except ConnectionError as e:
            if not str(e).startswith("org.bluez.Error.AlreadyExists"):  # paired already: the link is encrypted
                raise
        finally:
            with contextlib.suppress(ConnectionError):
                await call(Message(**manager, member="UnregisterAgent", signature="o", body=[agent]))
    finally:
        bus.disconnect()


# Patterns match by prefix, so every flags value is one: non-connectable beacons carry other flags than 0x06 (0x04, or
# none at all). Flagless ones are heard by their service data: BTHome, Xiaomi MiBeacon, SwitchBot.
_FLAGLESS_SERVICES = [b"\xd2\xfc", b"\x95\xfe", b"\x3d\xfd"]
_EVERY_ADVERTISER = [OrPattern(0, AdvertisementDataType.FLAGS, bytes([flags])) for flags in range(0x20)] + [
    OrPattern(0, AdvertisementDataType.SERVICE_DATA_UUID16, uuid) for uuid in _FLAGLESS_SERVICES
]
# BlueZ before 5.88 sized its add-monitor command in a byte: 8 patterns (34 bytes each) overflowed it and corrupted
# bluetoothd (double free, SEGV; fixed by bluez 5cf94acaea), and from 5.88 it drops the patterns past the controller's
# maximum (16 on a Pi). So every 7 patterns are a monitor, and a scanner, of their own.
_PATTERNS_PER_MONITOR = 7


async def _stop_all(scanners: list[BleakScanner]):
    for scanner in scanners:
        await scanner.stop()


class LocalAdapter:
    """A Bluetooth adapter of this machine, through bleak (BlueZ on Linux)."""

    is_pairable = True  # LE Secure Connections where the device offers it; through a scoped BlueZ agent on Linux

    def __init__(self, adapter: str | None = None):
        self.name = adapter or "local"
        self._options = {"bluez": {"adapter": adapter}} if adapter else {}
        self._scanners: list[BleakScanner] = []  # running: one, or a passive scan's one per monitor
        self._devices: dict[str, BLEDevice] = {}  # address -> last seen; connecting by it skips a scan
        self.is_passive = False  # set: a passive scan of every advertiser, the listeners' matchers choose
        self._is_passive_refused = False  # refused, or deaf: it scans actively from then on
        self._passive_since: float | None = None  # the passive scan running started then
        self._is_heard = False  # anyone, since the scan running started
        self._filter_check: asyncio.Task | None = None  # once: who filters the passive scan, said in the log
        self._on_advertisement: OnAdvertisement | None = None
        self._scan_lock = asyncio.Lock()
        self._is_scan_wanted = False  # started and not stopped: it scans again once no connect is underway
        self._connects = 0  # underway: no scan runs meanwhile

    async def set_scan_mode(self, is_active: bool):
        if self.is_passive == (not is_active):
            return
        self.is_passive = not is_active
        if self._scanners and self._on_advertisement:  # scanning: again, in the new mode
            await self.stop()
            await self.start(self._on_advertisement)

    async def start(self, on_advertisement: OnAdvertisement):
        self._on_advertisement = on_advertisement
        async with self._scan_lock:
            self._is_scan_wanted = True
            if not self._connects:
                await self._open_scanner()

    async def _open_scanner(self):
        on_advertisement = self._on_advertisement
        assert on_advertisement

        def on_detection(device: BLEDevice, adv_data: AdvertisementData):
            self._is_heard = True
            self._devices.pop(device.address, None)  # re-added last: the dict stays oldest first
            self._devices[device.address] = device
            if len(self._devices) > 1024:  # phones rotate their address: drop the oldest
                del self._devices[next(iter(self._devices))]
            on_advertisement(device, adv_data)

        # BlueZ refuses a passive scan without --experimental (Raspberry Pi OS's default): then it scans actively. With
        # it, a Pi 5 (BlueZ 5.82, no offload) passes adverts only through patterns on the flags (2026-10-14), as in HA.
        # BlueZ filters on the controller where it can, else in software: either is tried, and a passive scan that hears
        # no one falls back to active (`_note_deafness`). Who filters is only logged, it never holds the scan.
        self._is_heard = False
        if self.is_passive and not self._is_passive_refused:
            bluez = self._options.get("bluez", {})
            step = _PATTERNS_PER_MONITOR
            monitors = [_EVERY_ADVERTISER[i : i + step] for i in range(0, len(_EVERY_ADVERTISER), step)]
            try:  # macOS refuses a passive scan already when the scanner is made
                # bleak hands each of the adapter's scanners every advert: the last one reports, the others add patterns
                for patterns in monitors[1:] + monitors[:1]:
                    callback = on_detection if patterns is monitors[0] else None
                    scanner = BleakScanner(
                        detection_callback=callback, scanning_mode="passive", bluez={**bluez, "or_patterns": patterns}
                    )
                    await scanner.start()
                    self._scanners.append(scanner)
                self._passive_since = monotonic()
                if sys.platform == "linux" and not self._filter_check:
                    self._filter_check = asyncio.create_task(self._log_filtering())
                return
            except Exception as e:
                # BlueZ's advertisement monitor is missing (an old or non-experimental bluetoothd)
                with contextlib.suppress(Exception):
                    await _stop_all(self._scanners)
                self._scanners = []
                logger.warning(f"BLE {self.name} can't scan passively, scanning actively: {e}")
                self._is_passive_refused = True
        self.is_passive = False
        scanner = BleakScanner(detection_callback=on_detection, **self._options)
        await scanner.start()
        self._scanners = [scanner]

    async def stop(self):
        async with self._scan_lock:
            self._is_scan_wanted = False
            scanners, self._scanners = self._scanners, []
            if scanners:
                self._note_deafness()
                await _stop_all(scanners)

    def _note_deafness(self):
        """A passive scan ending that ran a while and heard no one: it scans actively from then on."""
        since, self._passive_since = self._passive_since, None
        if since is not None and not self._is_heard and monotonic() - since >= _PASSIVE_DEAF_SEC:
            logger.warning(
                f"BLE {self.name} heard no one scanning passively for {monotonic() - since:.0f} s, scanning actively"
            )
            self._is_passive_refused = True

    async def _log_filtering(self):
        adapter = self._options.get("bluez", {}).get("adapter") or "hci0"
        try:
            features = await asyncio.wait_for(_offload_features(adapter), 5)
        except Exception as e:
            return logger.debug(f"BLE {self.name}: who filters its passive scan is unknown: {e!r}")
        if features:
            logger.info(f"BLE {self.name} scans passively, filtered by the controller ({', '.join(features)})")
        else:
            logger.info(
                f"BLE {self.name} scans passively, filtered by BlueZ in software: the controller has no offload"
            )

    async def connect(self, address: str, on_disconnect: Callable[[], None]) -> BLEConnection:
        device = self._devices.get(address, address)
        client = BleakClient(device, disconnected_callback=lambda _: on_disconnect(), **self._options)
        # many adapters (the Raspberry Pi's included) stall a connect while discovering; the lock is held only to stop
        # and restart the scan, not for the connect, which may take bleak's whole timeout
        async with self._scan_lock:
            self._connects += 1
            scanners, self._scanners = self._scanners, []
        try:
            if scanners:
                self._note_deafness()
                await _stop_all(scanners)
            await client.connect()
        finally:
            async with self._scan_lock:
                self._connects -= 1
                if not self._connects and self._is_scan_wanted and not self._scanners:
                    await self._open_scanner()
        return _BleakConnection(client, self._options.get("bluez", {}).get("adapter") or "hci0")


class _BleakConnection:
    def __init__(self, client: BleakClient, adapter: str):
        self._client, self._adapter = client, adapter

    @property
    def mtu(self) -> int:
        # On BlueZ bleak says 23 until the MTU is acquired, though BlueZ exchanged the real one on connect and every
        # characteristic carries it; Matter's BTP sized its segments by the 23 and ran ~10x slower (2026-10-22).
        characteristics = self._client.services.characteristics.values()
        return max((c.max_write_without_response_size + 3 for c in characteristics), default=self._client.mtu_size)

    async def services(self) -> list[GattService]:
        return [
            GattService(
                service.uuid,
                service.handle,
                tuple(GattCharacteristic(c.uuid, c.handle, tuple(c.properties)) for c in service.characteristics),
            )
            for service in self._client.services
        ]

    async def read(self, handle: int) -> bytes:
        return bytes(await self._client.read_gatt_char(handle))

    async def write(self, handle: int, data: bytes, is_response_needed: bool = True):
        await self._client.write_gatt_char(handle, data, response=is_response_needed)

    async def start_notify(self, handle: int, callback: Callable[[bytes], None]):
        await self._client.start_notify(handle, lambda _, data: callback(bytes(data)))

    async def stop_notify(self, handle: int):
        await self._client.stop_notify(handle)

    async def pair(self):
        try:
            if sys.platform == "linux":  # bleak's pair() brings no agent: LE Secure Connections fails without one
                await pair_through_agent(self._adapter, self._client.address)
            else:  # the OS pairs on its own, with its own prompts
                await self._client.pair()
        except (ConnectionError, BleakError, EOFError) as e:  # org.bluez.Error.AuthenticationFailed, a dropped link
            raise BLEPairingError(f"Pairing failed: {e}") from e

    async def unpair(self):
        await self._client.unpair()

    async def disconnect(self):
        await self._client.disconnect()
