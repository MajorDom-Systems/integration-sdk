"""The Bluetooth router: what listeners hear from several radios, and which radio connects."""

import asyncio
import logging
from typing import Any
from unittest.mock import Mock
from uuid import UUID

import pytest

from majordom_integration_sdk.capabilities import BLEBusyError, BLEConnection, BLEDiscoveryInfo, BLEMatcher
from majordom_integration_sdk.peripherals import Endpoint, Peripherals
from majordom_integration_sdk.runtime.peripherals.providers.ble.router import BLEService
from majordom_integration_sdk.testing import FakeBLERouter, FakeBLESource

MATTER = UUID("0000fff6-0000-1000-8000-00805f9b34fb")
APPLE = 0x004C


class Listener:
    def __init__(self):
        self.found: list[BLEDiscoveryInfo] = []
        self.updated: list[BLEDiscoveryInfo] = []
        self.removed: list[BLEDiscoveryInfo] = []

    async def ble_did_discover_device(self, ble, info):
        self.found.append(info)

    async def ble_did_update_device(self, ble, info):
        self.updated.append(info)

    async def ble_did_remove_device(self, ble, info):
        self.removed.append(info)


async def settle():
    for _ in range(3):
        await asyncio.sleep(0)


@pytest.fixture
async def radios():
    near, far = (
        FakeBLESource("near", connection=Mock(spec=BLEConnection)),
        FakeBLESource("far", connection=Mock(spec=BLEConnection)),
    )
    ble = BLEService(sources=[near, far])
    await ble.start()
    yield ble, near, far
    await ble.stop()


async def test_listeners_of_the_same_service_all_hear_it(radios):
    ble, near, _ = radios
    first, second = Listener(), Listener()
    ble.register(first, {MATTER})
    ble.register(second, {MATTER})

    near.advertise("AA", service_data={str(MATTER): b"\x00"})
    await settle()
    assert len(first.found) == len(second.found) == 1


async def test_matchers_select_by_manufacturer_data_and_name(radios):
    ble, near, _ = radios
    homekit, named = Listener(), Listener()
    ble.register(homekit, [BLEMatcher(manufacturer_id=APPLE, manufacturer_data_start=b"\x06")])
    ble.register(named, [BLEMatcher(local_name_prefix="Improv")])

    near.advertise("AA", manufacturer_data={APPLE: b"\x10\x05"})  # an iPhone nearby
    near.advertise("BB", manufacturer_data={APPLE: b"\x06\x31"}, local_name="Improv-1")
    await settle()
    assert [i.device.address for i in homekit.found] == ["BB"]
    assert [i.device.address for i in named.found] == ["BB"]


async def test_a_device_heard_by_two_radios_is_one_device_seen_by_the_stronger(radios):
    ble, near, far = radios
    listener = Listener()
    ble.register(listener, {MATTER})

    far.advertise("AA", rssi=-90, service_uuids=[str(MATTER)])
    near.advertise("AA", rssi=-50, service_uuids=[str(MATTER)], local_name="Bulb")
    far.advertise("AA", rssi=-90, service_uuids=[str(MATTER)])  # no scan response: no name
    await settle()
    assert len(listener.found) == 1
    assert [i.source for i in listener.updated] == ["near"]
    assert ble.devices()[0].advertisement.local_name == "Bulb"


async def test_a_device_is_removed_once_no_radio_hears_it(radios):
    ble, near, far = radios
    listener = Listener()
    ble.register(listener, {MATTER})
    near.advertise("AA", service_uuids=[str(MATTER)])
    await settle()

    ble._removal_grace_sec = 0
    await ble.perform_scan()
    assert [i.device.address for i in listener.removed] == ["AA"]
    assert ble.devices() == []


async def test_a_device_whose_radio_is_leased_stays_until_the_lease_ends(radios):
    ble, near, far = radios
    listener = Listener()
    ble.register(listener, {MATTER})
    near.advertise("AA", service_uuids=[str(MATTER)])
    await settle()
    ble._removal_grace_sec = 0

    async with ble.exclusive("AA", owner="esphome"):  # its radio silenced while the user presses the button
        await ble.perform_scan()
        assert listener.removed == [] and len(ble.devices()) == 1
    await ble.perform_scan()
    assert [i.device.address for i in listener.removed] == ["AA"]


async def test_cancelled_listeners_hear_nothing(radios):
    ble, near, _ = radios
    listener = Listener()
    cancel = ble.register(listener, {MATTER})
    cancel()
    cancel()

    near.advertise("AA", service_uuids=[str(MATTER)])
    await settle()
    assert listener.found == []


async def test_connects_through_the_stronger_radio_and_falls_back(radios):
    ble, near, far = radios
    far.advertise("AA", rssi=-90)
    near.advertise("AA", rssi=-50)
    await settle()

    assert await ble.open_connection("AA") is near.connection
    near.connection = None
    assert await ble.open_connection("AA") is far.connection
    far.connection = None
    with pytest.raises(ConnectionError, match="near.*far"):
        await ble.open_connection("AA")


async def test_a_lease_takes_the_radio_hearing_the_device_best(radios):
    ble, near, far = radios
    far.advertise("AA", rssi=-90)
    near.advertise("AA", rssi=-50)
    await settle()

    async with ble.exclusive("AA", owner="matter") as lease:
        assert lease.source == "near"
        assert await lease.open_connection() is near.connection
        assert (near.connected, far.connected) == (["AA"], [])


async def test_a_lease_stops_only_its_radio_scanning_until_released(radios):
    ble, near, far = radios
    near.advertise("AA")
    await settle()

    async with ble.exclusive("AA", owner="matter"):
        assert near.on_advertisement is None
        assert far.on_advertisement is not None
        await ble.scan_actively(0)
        await ble._revive_silent()
        await ble.add_source(proxy := FakeBLESource("proxy"))
        assert near.on_advertisement is None
        assert proxy.on_advertisement is not None
    assert near.on_advertisement is not None


class PausableFakeBLESource(FakeBLESource):
    def __init__(self, name: str):
        super().__init__(name)
        self.calls: list[str] = []

    async def start(self, on_advertisement):
        self.calls.append("start")
        await super().start(on_advertisement)

    async def stop(self):
        self.calls.append("stop")
        await super().stop()

    async def pause_scanning(self):
        self.calls.append("pause")

    async def resume_scanning(self):
        self.calls.append("resume")


async def test_a_lease_pauses_a_radio_that_can_pause_instead_of_stopping_it(radios):
    ble, _, _ = radios
    await ble.add_source(proxy := PausableFakeBLESource("proxy"))
    proxy.advertise("AA", rssi=-10)
    await settle()

    async with ble.exclusive("AA", owner="matter") as lease:
        assert lease.source == "proxy"
        assert proxy.calls == ["start", "resume", "pause"]
    assert proxy.calls == ["start", "resume", "pause", "resume"]


async def test_a_radio_that_can_pause_is_paused_exactly_while_leased_across_a_router_restart(radios):
    """A lease held across a restart keeps its radio subscribed (its connects go through it) and muted; one that ended
    while the router was stopped leaves it hearing once the router starts."""
    ble, _, _ = radios
    await ble.add_source(proxy := PausableFakeBLESource("proxy"))
    proxy.advertise("AA", rssi=-10)
    await settle()

    async with ble.exclusive("AA", owner="matter"):
        await ble.stop()
        await ble.start()
        assert proxy.on_advertisement is not None and proxy.calls[-1] == "pause"
    assert proxy.calls[-1] == "resume"

    async with ble.exclusive("AA", owner="matter"):
        await ble.stop()
    await ble.start()
    assert proxy.on_advertisement is not None and proxy.calls[-1] == "resume"


async def test_a_radio_that_can_pause_added_while_leased_is_started_paused(radios):
    ble, _, _ = radios
    await ble.add_source(proxy := PausableFakeBLESource("proxy"))
    proxy.advertise("AA", rssi=-10)
    await settle()

    async with ble.exclusive("AA", owner="matter"):
        await ble.add_source(again := PausableFakeBLESource("proxy"))  # its node reconnected: another source
        assert again.calls == ["start", "pause"]  # subscribed for the lease's connects, and muted
    assert again.calls == ["start", "pause", "resume"] and again.on_advertisement is not None


async def test_a_second_lease_waits_then_takes_the_next_radio(radios):
    ble, near, far = radios
    far.advertise("AA", rssi=-90)
    near.advertise("AA", rssi=-50)
    await settle()

    async with ble.exclusive("AA", owner="matter"):
        started = asyncio.get_running_loop().time()
        async with ble.exclusive("AA", owner="improv", wait=0.05) as lease:
            assert lease.source == "far"
            assert asyncio.get_running_loop().time() - started >= 0.05


async def test_a_connect_skips_leased_radios_and_fails_when_all_are(radios):
    ble, near, far = radios
    far.advertise("AA", rssi=-90)
    near.advertise("AA", rssi=-50)
    await settle()

    async with ble.exclusive("AA", owner="matter"):
        assert await ble.open_connection("AA") is far.connection
        async with ble.exclusive("AA", owner="improv", wait=0):
            with pytest.raises(BLEBusyError):
                await ble.open_connection("AA", busy_timeout=0.5)


async def test_a_lease_cycles_through_busy_radios_until_it_gives_up(radios):
    ble, near, far = radios
    far.advertise("AA", rssi=-90)
    near.advertise("AA", rssi=-50)
    await settle()

    async with ble.exclusive("AA", owner="matter"), ble.exclusive("AA", owner="matter", wait=0):
        started = asyncio.get_running_loop().time()
        with pytest.raises(BLEBusyError, match="hear AA are busy"):
            async with ble.exclusive("AA", owner="improv", busy_timeout=0.1, wait=0.02):
                pass
        assert asyncio.get_running_loop().time() - started >= 0.1


async def test_a_lease_freed_meanwhile_is_taken_on_the_next_round(radios):
    ble, near, far = radios
    near.advertise("AA", rssi=-50)
    await settle()

    held = asyncio.Event()

    async def hold():
        async with ble.exclusive("AA", owner="matter"):
            held.set()
            await asyncio.sleep(0.03)

    task = asyncio.create_task(hold())
    await held.wait()
    async with ble.exclusive("AA", owner="improv", wait=0.01) as lease:  # only near hears it
        assert lease.source == "near"
    await task


async def test_a_cancelled_lease_releases_its_radio(radios):
    ble, near, _ = radios
    near.advertise("AA")
    await settle()
    held = asyncio.Event()

    async def hold():
        async with ble.exclusive("AA", owner="matter"):
            held.set()
            await asyncio.Event().wait()

    task = asyncio.create_task(hold())
    await held.wait()
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    assert near.on_advertisement is not None
    async with ble.exclusive("AA", owner="improv", wait=0) as lease:
        assert lease.source == "near"


async def test_a_lease_cancelled_while_waiting_holds_nothing(radios):
    ble, near, far = radios
    near.advertise("AA")
    await settle()

    async with ble.exclusive("AA", owner="matter"):
        waiting = asyncio.create_task(ble.exclusive("AA", owner="improv", wait=1).__aenter__())
        await settle()
        waiting.cancel()
        with pytest.raises(asyncio.CancelledError):
            await waiting
    async with ble.exclusive("AA", owner="improv", wait=0) as lease:
        assert lease.source == "near"
    assert near.on_advertisement and far.on_advertisement


async def test_a_listener_registered_later_hears_devices_already_around(radios):
    ble, near, _ = radios
    near.advertise("AA", service_uuids=[str(MATTER)])
    await settle()

    listener = Listener()
    ble.register(listener, {MATTER})
    await settle()
    assert [i.device.address for i in listener.found] == ["AA"]


def test_a_fake_router_shows_who_registered_for_what():
    router = FakeBLERouter()
    cancel = router.register(listener := Listener(), [MATTER])
    registered = [(listener, [BLEMatcher(service_uuid=MATTER)])]
    assert router.registrations == registered

    router.registrations.clear()  # a copy: reading it changes nothing
    assert router.registrations == registered
    cancel()
    assert router.registrations == []


async def test_a_radio_that_fails_to_stop_is_let_go_of_all_the_same(radios):
    ble, near, _ = radios

    class Gone(FakeBLESource):
        async def stop(self):
            raise ConnectionError("its node went away")

    await ble.add_source(Gone("proxy"))
    await ble.remove_source("proxy")
    near.advertise("AA", service_uuids=[str(MATTER)])
    await settle()
    assert ble.devices()[0].source == "near" and "proxy" not in ble._candidates("AA")


async def test_a_stopped_router_lets_go_of_the_radios_it_was_bound_to():
    proxy, given = FakeBLESource("esphome:aa"), FakeBLESource("given")
    ble = BLEService(sources=[given])
    ble.peripherals = Peripherals({"ble": [Endpoint("ble", "esphome-proxy", "esphome:aa", instance=proxy)]})
    await ble.start()
    await ble.stop()
    assert list(ble._sources) == ["given"]  # the runtime binds them anew before its next start

    ble.peripherals = Peripherals({"ble": []})  # the node went meanwhile
    await ble.start()
    assert list(ble._sources) == ["given"] and proxy.on_advertisement is None
    await ble.stop()


async def test_a_silent_radio_is_restarted(radios):
    ble, near, far = radios
    near.on_advertisement = None  # bluetoothd restarted: the scanner is gone without a word
    far.advertise("AA")
    await settle()

    ble._silence_sec = 0.01
    await asyncio.sleep(0.02)
    far.advertise("AA")
    await ble._revive_silent()
    assert near.on_advertisement is not None  # listening again


async def test_a_silent_radio_whose_loss_is_reported_otherwise_is_never_restarted():
    proxy = FakeBLESource("esphome:aa", is_loss_reported=True)  # the node's API connection tells when it goes
    ble = BLEService(sources=[proxy])
    await ble.start()
    hearing = proxy.on_advertisement

    ble._silence_sec = 0.01
    await asyncio.sleep(0.02)  # no Bluetooth device around it
    await ble._revive_silent()
    assert proxy.on_advertisement is hearing  # still subscribed: a restart would drop the links it proxies
    await ble.stop()


async def test_a_local_adapter_stops_scanning_while_it_connects(monkeypatch):
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    scanning = []

    class Scanner:
        def __init__(self, **kwargs):
            pass

        async def start(self):
            scanning.append(True)

        async def stop(self):
            scanning.append(False)

    class Client:
        def __init__(self, device, **kwargs):
            pass

        async def connect(self):
            assert scanning[-1] is False, "connecting while discovering: many adapters stall"

    monkeypatch.setattr(module, "BleakScanner", Scanner)
    monkeypatch.setattr(module, "BleakClient", Client)
    adapter = LocalAdapter("hci0")
    await adapter.start(lambda device, adv: None)

    await adapter.connect("AA", lambda: None)
    assert scanning == [True, False, True]


def test_a_local_connection_reports_the_mtu_bluez_negotiated():
    from types import SimpleNamespace

    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import _BleakConnection

    # bleak reports BlueZ's MTU as 23 until it is acquired, while every characteristic already knows the real one
    characteristics = {1: SimpleNamespace(max_write_without_response_size=244)}
    client = SimpleNamespace(mtu_size=23, services=SimpleNamespace(characteristics=characteristics))

    assert _BleakConnection(client, "hci0").mtu == 247


async def test_a_device_is_seen_as_the_strongest_radio_hears_it(radios):
    ble, near, far = radios
    far.advertise("AA", rssi=-90, service_uuids=[str(MATTER)])
    near.advertise("AA", rssi=-50, service_uuids=[str(MATTER)])
    await settle()

    info = ble.devices()[0]
    assert (info.source, info.rssi) == ("near", -50)
    assert info.last_seen > 0
    assert info.device.details == "near"  # bleak's device as that radio has it


async def test_a_service_data_matcher_needs_the_data(radios):
    ble, near, _ = radios
    listener = Listener()
    ble.register(listener, [BLEMatcher(service_data_uuid=MATTER)])

    near.advertise("AA", service_uuids=[str(MATTER)])  # only listed: no data to read
    near.advertise("BB", service_data={str(MATTER): b"\x00"})
    await settle()
    assert [i.device.address for i in listener.found] == ["BB"]


@pytest.fixture
def scanners(monkeypatch):
    """The scanners local adapters open: their arguments, in order."""
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module

    opened: list[dict] = []

    class Scanner:
        def __init__(self, detection_callback=None, scanning_mode="active", bluez=None, **kwargs):
            self.args = {
                "mode": scanning_mode,
                "patterns": (bluez or {}).get("or_patterns"),
                "on_detection": detection_callback,
                "scanning": False,
            }

        async def start(self):
            if self.args["mode"] == "passive" and opened and opened[-1].get("refuse_passive"):
                raise RuntimeError("passive scanning needs BlueZ's advertisement monitor")
            self.args["scanning"] = True
            opened.append(self.args)

        async def stop(self):
            self.args["scanning"] = False

    monkeypatch.setattr(module, "BleakScanner", Scanner)
    return opened


async def test_local_adapters_hear_every_advertiser_and_the_matchers_choose(scanners):
    from bleak.assigned_numbers import AdvertisementDataType as T
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData

    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    ble = BLEService(sources=[LocalAdapter("hci0")])
    matter, everything = Listener(), Listener()
    ble.register(matter, {MATTER})
    ble.register(everything, [BLEMatcher()])
    await ble.start()
    assert scanners[-1]["mode"] == "passive"
    patterns = {p for scanner in scanners if scanner["scanning"] for p in scanner["patterns"]}
    assert {(0, T.FLAGS, b"\x02"), (0, T.FLAGS, b"\x06"), (0, T.FLAGS, b"\x1a")} <= patterns

    hear = scanners[-1]["on_detection"]
    hear(BLEDevice("AA", None, {}), AdvertisementData(None, {APPLE: b"\x10\x05"}, {}, [], None, -60, ()))
    hear(BLEDevice("BB", None, {}), AdvertisementData(None, {}, {str(MATTER): b"\x00"}, [], None, -60, ()))
    await settle()
    assert [i.device.address for i in matter.found] == ["BB"]
    assert len(everything.found) == 2
    await ble.stop()


async def test_a_passive_scan_keeps_each_bluez_monitor_under_8_patterns(scanners):
    """BlueZ before 5.88 overflowed its add-monitor command from 8 patterns on and crashed (a Pi 4, 2026-12-15)."""
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import _EVERY_ADVERTISER, LocalAdapter

    adapter = LocalAdapter("hci0")
    await adapter.set_scan_mode(is_active=False)
    await adapter.start(lambda device, adv: None)

    assert all(scanner["mode"] == "passive" and len(scanner["patterns"]) <= 7 for scanner in scanners)
    assert sorted(p for scanner in scanners for p in scanner["patterns"]) == sorted(_EVERY_ADVERTISER)
    assert [scanner["on_detection"] is not None for scanner in scanners] == [False] * (len(scanners) - 1) + [True]
    await adapter.stop()
    assert not any(scanner["scanning"] for scanner in scanners)


async def test_a_passive_scan_refused_midway_leaves_no_monitor_and_scans_actively(scanners, monkeypatch):
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    Scanner: Any = module.BleakScanner  # the fixture's

    class Refusing(Scanner):
        async def start(self):
            if self.args["mode"] == "passive" and len(scanners) == 2:
                raise RuntimeError("no more monitors")
            await super().start()

    monkeypatch.setattr(module, "BleakScanner", Refusing)
    adapter = LocalAdapter("hci0")
    await adapter.set_scan_mode(is_active=False)
    await adapter.start(lambda device, adv: None)

    assert [(scanner["mode"], scanner["scanning"]) for scanner in scanners] == [
        ("passive", False),
        ("passive", False),
        ("active", True),
    ]
    await adapter.stop()


async def test_local_adapters_scan_passively_and_actively_in_bursts(scanners):
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    ble = BLEService(sources=[LocalAdapter("hci0")])
    await ble.start()
    assert scanners[-1]["mode"] == "passive"

    await ble.scan_actively(0.05)  # a pairing window: names come in scan responses
    assert scanners[-1]["mode"] == "active"
    await asyncio.sleep(0.1)
    assert scanners[-1]["mode"] == "passive"
    await ble.stop()


async def test_an_adapter_without_passive_scanning_scans_actively(scanners, caplog):
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    ble = BLEService(sources=[LocalAdapter("hci0")])
    await ble.start()
    await ble.scan_actively(0.01)
    scanners[-1]["refuse_passive"] = True
    await asyncio.sleep(0.05)  # the burst ends: back to passive, refused
    assert scanners[-1]["mode"] == "active"
    assert "can't scan passively" in caplog.text
    await ble.stop()


async def test_a_passive_scan_that_hears_no_one_scans_actively_from_then_on(scanners, monkeypatch, caplog):
    """A Pi 4 (BCM43455, BlueZ 5.82): the passive scan is deaf, and each restart of it crashed bluetoothd."""
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    monkeypatch.setattr(module, "_PASSIVE_DEAF_SEC", 0.01)
    ble = BLEService(sources=[LocalAdapter("hci0")])
    ble._silence_sec = 0.02
    await ble.start()
    assert scanners[-1]["mode"] == "passive"

    await asyncio.sleep(0.03)
    await ble._revive_silent()
    assert scanners[-1]["mode"] == "active" and "heard no one scanning passively" in caplog.text

    await ble.scan_actively(0.05)
    await asyncio.sleep(0.1)  # a burst ends: still active
    assert scanners[-1]["mode"] == "active"
    await ble.stop()


async def test_a_passive_scan_that_hears_someone_stays_passive(scanners, monkeypatch):
    from bleak.backends.device import BLEDevice
    from bleak.backends.scanner import AdvertisementData

    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    monkeypatch.setattr(module, "_PASSIVE_DEAF_SEC", 0.01)
    ble = BLEService(sources=[LocalAdapter("hci0")])
    await ble.start()
    scanners[-1]["on_detection"](
        BLEDevice("AA", None, {}), AdvertisementData("Lamp", {APPLE: b"\x10"}, {}, [], None, -60, ())
    )  # named: no name burst
    await asyncio.sleep(0.03)

    await ble.scan_actively(0.05)
    await asyncio.sleep(0.1)
    assert [scanner["mode"] for scanner in scanners if scanner["on_detection"]] == ["passive", "active", "passive"]
    await ble.stop()


async def test_the_passive_filtering_is_checked_but_never_holds_the_scan(scanners, monkeypatch, caplog):
    """No controller offload: BlueZ filters in software, and that is tried all the same (a Pi 5 hears through it)."""
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    checked = asyncio.Event()

    async def no_offload(adapter: str) -> list[str]:
        await checked.wait()
        return []

    monkeypatch.setattr(module, "_offload_features", no_offload)
    monkeypatch.setattr(module.sys, "platform", "linux")
    caplog.set_level(logging.INFO)
    ble = BLEService(sources=[LocalAdapter("hci0")])
    await ble.start()
    assert scanners[-1]["mode"] == "passive"  # scanning before the check answered

    checked.set()
    await settle()
    assert "BLE hci0 scans passively, filtered by BlueZ in software: the controller has no offload" in caplog.text
    await ble.stop()


async def test_a_rescan_waits_until_a_local_adapter_has_connected(scanners, monkeypatch):
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    connecting, connected = asyncio.Event(), asyncio.Event()

    class Client:
        def __init__(self, device, **kwargs):
            pass

        async def connect(self):
            connecting.set()
            await connected.wait()

    monkeypatch.setattr(module, "BleakClient", Client)
    ble = BLEService(sources=[LocalAdapter("hci0")])
    await ble.start()
    connection = asyncio.create_task(ble.open_connection("AA"))
    await connecting.wait()
    burst = asyncio.create_task(ble.scan_actively(1))  # a pairing window opens meanwhile
    await settle()
    assert not any(s["scanning"] for s in scanners), "discovering while connecting: many adapters stall"

    connected.set()
    await connection
    await burst
    assert [s["mode"] for s in scanners if s["scanning"]] == ["active"]
    await ble.stop()


class ScanModeFakeBLESource(FakeBLESource):
    def __init__(self, name: str):
        super().__init__(name)
        self.modes: list[bool] = []

    async def set_scan_mode(self, is_active: bool):
        self.modes.append(is_active)


async def test_a_pairing_window_switches_every_source_that_can_to_active_scanning():
    radio = ScanModeFakeBLESource("hci0")
    ble = BLEService(sources=[radio, FakeBLESource("proxy")])  # one that can't switch is left as it is
    await ble.start()
    assert radio.modes == [False]  # passive from the start

    await ble.scan_actively(0.02)
    assert radio.modes == [False, True]
    await asyncio.sleep(0.05)
    assert radio.modes == [False, True, False]
    await ble.stop()


async def test_a_pairing_window_closed_early_scans_passively_again():
    radio = ScanModeFakeBLESource("hci0")
    ble = BLEService(sources=[radio])
    await ble.start()
    await ble.scan_actively(60)

    await ble.scan_passively()
    assert radio.modes == [False, True, False]
    await ble.stop()


async def test_a_proxy_without_a_free_connection_slot_is_tried_last():
    full = FakeBLESource("full", connection=Mock(spec=BLEConnection), free_slots=0)
    free = FakeBLESource("free", connection=Mock(spec=BLEConnection), free_slots=2)
    ble = BLEService(sources=[full, free])
    await ble.start()
    full.advertise("AA", rssi=-40)
    free.advertise("AA", rssi=-80)
    await settle()

    await ble.open_connection("AA")
    assert (full.connected, free.connected) == ([], ["AA"])
    await ble.stop()


async def test_the_router_hears_through_the_proxies_an_integration_brings_along(tmp_path):
    from support import changed, run

    from majordom_integration_sdk.peripherals import BLEProxy, Need
    from majordom_integration_sdk.testing import FakePeripheral

    ble, proxy = BLEService(), FakeBLESource("esphome:aa")
    esphome = FakePeripheral("esphome", [Need("ble", ["router"], is_required=False)], answer=True)
    runtime = await run(tmp_path, ble, esphome)

    esphome.provided.append(BLEProxy(proxy, name="aa:bb"))  # a node connected, known by its Bluetooth MAC
    await changed(runtime, esphome)
    assert proxy.on_advertisement is not None  # heard through
    assert runtime.peripheral("esphome/aa:bb") is esphome.provided[0]

    again = FakeBLESource("esphome:aa")  # it reconnected: another source under the same name
    esphome.provided[:] = [BLEProxy(again)]
    await changed(runtime, esphome)
    assert proxy.on_advertisement is None and again.on_advertisement is not None

    esphome.provided.clear()  # gone
    await changed(runtime, esphome)
    assert again.on_advertisement is None


async def test_a_manufacturer_id_alone_selects_devices_that_advertise_no_service(radios):
    """Ported from feature/ble-manufacturer-filter: HomeKit (HAP-BLE) accessories advertise Apple manufacturer data
    and no service UUID."""
    ble, near, _ = radios
    by_service, by_manufacturer = Listener(), Listener()
    ble.register(by_service, {MATTER})
    ble.register(by_manufacturer, [BLEMatcher(manufacturer_id=APPLE)])

    near.advertise("AA", service_uuids=[str(MATTER)])
    near.advertise("BB", manufacturer_data={APPLE: b"\x06\x31"})
    near.advertise("CC", manufacturer_data={0x0059: b"\x01"})
    await settle()
    assert [i.device.address for i in by_service.found] == ["AA"]
    assert [i.device.address for i in by_manufacturer.found] == ["BB"]


async def test_changed_manufacturer_data_is_an_update(radios):
    ble, near, _ = radios
    listener = Listener()
    ble.register(listener, [BLEMatcher(manufacturer_id=APPLE)])

    for data in (b"\x06\x31\x01", b"\x06\x31\x01", b"\x06\x31\x02"):
        near.advertise("BB", manufacturer_data={APPLE: data})
        await settle()
    assert (len(listener.found), len(listener.updated)) == (1, 1)


async def test_a_name_heard_once_stays_with_the_device_under_passive_scanning(radios):
    ble, near, _ = radios
    listener = Listener()
    ble.register(listener, {MATTER})

    near.advertise("AA", local_name="KAJPLATS WS BULB", service_data={str(MATTER): b"\x00"})  # a scan response
    near.advertise("AA", service_data={str(MATTER): b"\x00"})  # passive: no scan response, no name
    await settle()
    assert [i.advertisement.local_name for i in listener.found] == ["KAJPLATS WS BULB"]
    assert not listener.updated  # a name missing from a passive sighting isn't a change
    assert ble.devices()[0].advertisement.local_name == "KAJPLATS WS BULB"


async def test_a_new_device_without_a_name_gets_a_short_active_burst_bounded_in_time():
    radio = ScanModeFakeBLESource("hci0")
    ble = BLEService(sources=[radio])
    ble._name_burst_sec = 0.02
    await ble.start()

    radio.advertise("AA", service_data={str(MATTER): b"\x00"})
    radio.advertise("BB", service_data={str(MATTER): b"\x00"})  # within the same window: no second burst
    await settle()
    assert radio.modes == [False, True]
    await asyncio.sleep(0.05)
    assert radio.modes == [False, True, False]

    radio.advertise("CC", local_name="named")  # a name of its own needs no burst
    radio.advertise("DD")  # nor does one heard before the burst interval passed
    await settle()
    assert radio.modes == [False, True, False]
    await ble.stop()


async def test_a_connection_block_disconnects_when_it_ends(radios):
    ble, near, _ = radios
    near.advertise("AA")
    await settle()

    async with ble.connect("AA") as connection:
        assert connection is near.connection
        connection.disconnect.assert_not_awaited()
    connection.disconnect.assert_awaited_once()


async def test_a_connect_waits_for_a_leased_radio_to_come_back(radios):
    ble, near, far = radios
    near.advertise("AA")
    await settle()
    far.connection = None  # only near reaches it

    async with ble.exclusive("AA", owner="matter"):
        waiting = asyncio.create_task(ble.open_connection("AA", busy_timeout=2))
        await asyncio.sleep(0.3)
        assert not waiting.done()
    assert await waiting is near.connection


async def test_a_connection_ends_after_its_max_duration(radios):
    ble, near, _ = radios
    near.advertise("AA")
    await settle()

    with pytest.raises(TimeoutError):
        async with ble.connect("AA", max_duration=0.05) as connection:
            await asyncio.sleep(1)
    connection.disconnect.assert_awaited_once()

    opened = await ble.open_connection("AA", max_duration=0.05)
    await asyncio.sleep(0.1)
    opened.disconnect.assert_awaited()


async def test_a_lease_gives_its_radio_back_after_its_max_duration(radios):
    ble, near, _ = radios
    near.advertise("AA")
    await settle()

    with pytest.raises(TimeoutError):
        async with ble.exclusive("AA", owner="matter", max_duration=0.05):
            await asyncio.sleep(1)
    async with ble.exclusive("AA", owner="improv", busy_timeout=0.1) as lease:
        assert lease.source == "near"


def test_a_need_is_made_optional_by_calling_it():
    from majordom_integration_sdk.capabilities import BLE_ROUTER

    optional = BLE_ROUTER(is_required=False)
    assert (optional.family, optional.dialects, optional.is_required) == ("ble", ["router"], False)
    assert BLE_ROUTER.is_required


async def test_a_proxy_without_a_free_connection_slot_is_skipped_until_one_frees():
    full = FakeBLESource("full", connection=Mock(spec=BLEConnection), free_slots=0)
    ble = BLEService(sources=[full])
    await ble.start()
    full.advertise("AA")
    await settle()

    with pytest.raises(BLEBusyError):
        await ble.open_connection("AA", busy_timeout=0.5)
    assert full.connected == []
    full.free_slots = 1
    await ble.open_connection("AA")
    assert full.connected == ["AA"]
    await ble.stop()


async def test_a_device_heard_only_by_a_radio_leased_for_another_stays_until_the_lease_ends(radios):
    ble, near, far = radios
    listener = Listener()
    ble.register(listener, {MATTER})
    near.advertise("AA", service_uuids=[str(MATTER)])
    near.advertise("BB")
    await settle()
    ble._removal_grace_sec = 0

    async with ble.exclusive("BB", owner="esphome"):  # near paused: it can't hear AA meanwhile
        await ble.perform_scan()
        assert listener.removed == []
    await ble.perform_scan()
    assert [i.device.address for i in listener.removed] == ["AA"]


async def test_a_radio_that_never_hears_anything_is_restarted_less_and_less_often():
    quiet = FakeBLESource("quiet")  # an RF-quiet place: nothing to hear, nothing wrong
    ble = BLEService(sources=[quiet])
    await ble.start()
    ble._silence_sec = 0.05
    restarts = 0
    for _ in range(30):
        await asyncio.sleep(0.01)
        hearing = quiet.on_advertisement
        await ble._revive_silent()
        restarts += quiet.on_advertisement is not hearing
    assert restarts == 2  # after 0.05 s, then 0.1 s more; the next waits 0.2 s

    quiet.advertise("AA")  # heard: back to the short interval
    await asyncio.sleep(0.06)
    hearing = quiet.on_advertisement
    await ble._revive_silent()
    assert quiet.on_advertisement is not hearing
    await ble.stop()


async def test_a_local_adapter_holds_no_scan_lock_while_it_connects(monkeypatch):
    from majordom_integration_sdk.runtime.peripherals.providers.ble import bluez as module
    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import LocalAdapter

    scanning: list[bool] = []
    connecting, connected = asyncio.Event(), asyncio.Event()

    class Scanner:
        def __init__(self, **kwargs):
            pass

        async def start(self):
            scanning.append(True)

        async def stop(self):
            scanning.append(False)

    class Client:
        def __init__(self, device, **kwargs):
            pass

        async def connect(self):
            connecting.set()
            await connected.wait()

    monkeypatch.setattr(module, "BleakScanner", Scanner)
    monkeypatch.setattr(module, "BleakClient", Client)
    adapter = LocalAdapter("hci0")
    await adapter.start(lambda device, adv: None)
    connection = asyncio.create_task(adapter.connect("AA", lambda: None))
    await connecting.wait()

    await asyncio.wait_for(adapter.stop(), 0.1)  # bleak's connect may take its whole timeout
    await asyncio.wait_for(adapter.start(lambda device, adv: None), 0.1)
    assert scanning == [True, False], "discovering while connecting: many adapters stall"
    connected.set()
    await connection
    assert scanning == [True, False, True]


def test_local_adapters_hear_beacons_without_flags_and_with_any_flags():
    from bleak.assigned_numbers import AdvertisementDataType as T

    from majordom_integration_sdk.runtime.peripherals.providers.ble.bluez import _EVERY_ADVERTISER

    patterns = {(p.start_position, p.ad_data_type, bytes(p.content_of_pattern)) for p in _EVERY_ADVERTISER}
    assert (0, T.FLAGS, b"\x04") in patterns  # LE only, not discoverable: a non-connectable beacon's flags
    for uuid in (b"\xd2\xfc", b"\x95\xfe", b"\x3d\xfd"):  # BTHome, Xiaomi MiBeacon, SwitchBot, often flagless
        assert (0, T.SERVICE_DATA_UUID16, uuid) in patterns
