"""What a runtime runs by default, given explicitly: the defaults keep a composition root short and replaceable. Each
call builds new ones, so no two runtimes share a peripheral.

Under the Hub, hardware first (the order given is the order of preference)::

    Runtime(data, [Pinned(*mine), FixedPeripherals(*soldered), *default_peripherals(), *integrations], platform=...)

In library mode, one integration with what it needs::

    Runtime(data, [*default_peripherals(), HueController(platform)], platform=platform)
    Runtime(data, [HostNetwork(), ZeroconfDiscoveryService(), HueController(platform)], platform=platform)
"""

from __future__ import annotations

import functools
import logging

from majordom_integration_sdk.peripherals import Peripheral
from majordom_integration_sdk.runtime.peripherals.hardware.catalog import Catalog
from majordom_integration_sdk.runtime.peripherals.hardware.host import BluetoothAdapters, HostNetwork
from majordom_integration_sdk.runtime.peripherals.hardware.usb import UsbScanner
from majordom_integration_sdk.runtime.peripherals.providers.ble.router import BLEService
from majordom_integration_sdk.runtime.peripherals.providers.ssdp import SSDPDiscoveryService
from majordom_integration_sdk.runtime.peripherals.services.builtin import otbr, silabs_multiprotocol
from majordom_integration_sdk.runtime.peripherals.services.compose import Compose

log = logging.getLogger(__name__)


def default_peripherals(*, listen_address: str = "127.0.0.1") -> list[Peripheral]:
    """Everything the SDK runs around integrations, in the order it binds: the sticks plugged in (by
    `default_usb_drivers`) before the containers that serve over them, Docker Compose that runs those, the
    multiprotocol border router before the standalone one, the Bluetooth router before the integrations, so it takes
    every adapter. On-demand ones run only while used. The containers on the host network answer on
    ``listen_address`` (`Compose`): the hub only by default. The scanner refreshes the firmware catalog Compose takes
    the host images from."""
    zeroconf, catalog = _zeroconf(), Catalog.default()
    return [
        UsbScanner(catalog=catalog),
        BluetoothAdapters(),
        HostNetwork(),
        Compose(listen_address, catalog),
        silabs_multiprotocol(),
        otbr(),
        BLEService(),
        *([zeroconf()] if zeroconf else []),
        SSDPDiscoveryService(),
    ]


@functools.cache  # said once
def _zeroconf() -> type[Peripheral] | None:
    try:
        from majordom_integration_sdk.runtime.peripherals.providers.zeroconf import ZeroconfDiscoveryService
    except ImportError:
        log.warning('No DNS-SD without zeroconf: pip install "majordom-integration-sdk[discovery]"')
        return None
    return ZeroconfDiscoveryService


__all__ = ["default_peripherals"]
