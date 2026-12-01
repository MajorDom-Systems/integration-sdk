"""Hardware soldered on the board, as peripherals."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from majordom_integration_sdk.peripherals import Peripheral, UsbDriver
from majordom_integration_sdk.runtime.peripherals.hardware.catalog import Catalog, CatalogError
from majordom_integration_sdk.runtime.peripherals.hardware.drivers import default_usb_drivers
from majordom_integration_sdk.runtime.peripherals.hardware.usb import Radio


@dataclass(frozen=True)
class FixedRadio:
    """A radio wired to the board: used without asking, by the driver named ``driver``. With no ``firmware`` that
    driver identifies it; ``params`` override the firmware's serial settings where the board wires them otherwise, and
    may name the line wired to its reset (``reset_gpio``, e.g. ``gpiochip0:23``) for a multi-PAN RCP on a bare UART."""

    name: str
    path: str
    driver: str
    firmware: str | None = None
    params: Mapping[str, Any] = field(default_factory=dict)


OS_PLATFORMS = Path("/etc/majordom/platforms")  # where the MajorDom OS image names the boards it is built on


def read_platforms(path: Path = OS_PLATFORMS) -> list[str]:
    """The platforms listed at ``path``, one per line: a board of the firmware catalog (``majordom/hub1-cm4/r1``) or
    the path of a local ``board.toml``, relative to the list's folder; ``#`` starts a comment. None without the file."""
    if not path.exists():
        return []
    lines = (line.split("#", 1)[0].strip() for line in path.read_text().splitlines())
    return [str(path.parent / line) if line.endswith(".toml") else line for line in lines if line]


def platform_radios(platforms: Sequence[str], catalog: Catalog | None = None) -> list[FixedRadio]:
    """The radios wired to the host on ``platforms`` (see `read_platforms`), as the firmware ``catalog`` describes
    them. Platforms combine, but never share a pin or a slot name."""
    if not platforms:
        return []
    catalog = catalog or Catalog.default()
    drivers, radios, taken = default_usb_drivers(catalog), [], set()
    for platform in platforms:
        for slot in catalog.platform(platform, drivers):
            params = slot["params"]
            for claim in filter(None, (slot["name"], slot["path"], params.get("reset_gpio"))):
                if claim in taken:
                    raise CatalogError(f"{platform}: {claim} is taken by another platform")
                taken.add(claim)
            radios.append(FixedRadio(slot["name"], slot["path"], slot["driver"], slot.get("firmware"), params))
    return radios


class FixedPeripherals(Peripheral):
    """What is wired to the host, as its owner describes it (the Hub reads the OS image's platforms): each one whose
    path exists is brought along, a radio as a `Radio`.

        FixedPeripherals(
            FixedRadio("mg26", "/dev/ttyAMA3", "silabs", "multipan-rcp", {"baud": 115200, "flow_control": False})
        )
        FixedPeripherals(*platform_radios(read_platforms()))  # the MajorDom OS image
        FixedPeripherals(*platform_radios(["hub1-cm4"], catalog), catalog=catalog)  # a DIY build of a catalog board
    """

    name = "board"

    def __init__(self, *radios: FixedRadio, drivers: Sequence[UsbDriver] | None = None, catalog: Catalog | None = None):
        self.radios, self.drivers = radios, default_usb_drivers(catalog) if drivers is None else list(drivers)
        self._present: list[Radio] = []

    @property
    def provides(self) -> list[Radio]:
        return self._present

    async def start(self):
        drivers = {driver.name: driver for driver in self.drivers}
        present = []
        for fixed in self.radios:
            if not Path(fixed.path).exists():
                continue
            driver = drivers[fixed.driver]
            known = driver if fixed.firmware else None
            radio = Radio(fixed.name, fixed.path, lambda driver=driver: [driver], known, fixed.firmware, fixed.params)
            await (radio.check_bluetooth() if known else radio.recognise())
            present.append(radio)
        self._present = present

    async def stop(self):
        self._present = []
