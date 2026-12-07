"""The firmware catalog: which radio boards exist, which firmware builds each can run and the host images run next to
them, as the firmware repo publishes them on its signed channel: ``stable.json`` and ``dev.json``, each self-contained.
A copy of the channel ships with the SDK as the offline fallback (``firmware_offline_fallback/``); `Catalog.refresh`
replaces it with the channel's when that verifies against the bundled ``firmware_channel.pub``."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import re
import tomllib
import urllib.request
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    from majordom_integration_sdk.peripherals import UsbDriver

log = logging.getLogger(__name__)

# Regenerate: `python -m majordom_integration_sdk.runtime.peripherals.hardware.catalog`
OFFLINE_FALLBACK = Path(__file__).with_name("firmware_offline_fallback")
CHANNEL_KEY = Path(__file__).with_name("firmware_channel.pub")
CHANNEL_URL = "https://majordom-systems.github.io/firmware/v1/"
CATALOG_ENV = "MAJORDOM_FIRMWARE_CATALOG"  # a folder with the channel's files, in place of the offline fallback
CHANNEL_ENV = "MAJORDOM_FIRMWARE_CHANNEL"  # the hub's channel, `stable` by default
CHANNELS = ("stable", "dev")
SCHEMA = 2

type Json = Mapping[str, Any]


class CatalogError(ValueError):
    pass


@dataclass(frozen=True)
class Build:
    package: str
    version: str
    url: str
    sha256: str
    params: Mapping[str, Any]  # the firmware's serial settings: ``baud``, ``flow_control``
    protocol: str  # what it speaks, an `Endpoint.dialect`: its driver is the one handling it


class Catalog:
    """One shared by the drivers and the scanner sees what a refresh brings. The hub's ``channel`` picks the boards
    sticks are recognised by and the host images run; a radio's own channel picks its builds."""

    def __init__(self, channels: Mapping[str, Json], channel: str = "stable"):
        if channel not in CHANNELS:
            raise CatalogError(f"No such channel {channel!r}: {', '.join(CHANNELS)}")
        self.channels, self.channel = channels, channel

    @property
    def boards(self) -> Json:
        return self.channels[self.channel]["boards"]

    @classmethod
    def read(cls, folder: Path, channel: str = "stable") -> Catalog:
        return cls({name: json.loads((folder / f"{name}.json").read_bytes()) for name in CHANNELS}, channel)

    @classmethod
    def default(cls) -> Catalog:
        """The one ``MAJORDOM_FIRMWARE_CATALOG`` points at, else the offline fallback; the hub's channel is
        ``MAJORDOM_FIRMWARE_CHANNEL``."""
        return cls.read(Path(os.environ.get(CATALOG_ENV) or OFFLINE_FALLBACK), os.environ.get(CHANNEL_ENV) or "stable")

    async def refresh(self, url: str = CHANNEL_URL, public_key: str | None = None) -> bool:
        """Take the channel's catalog at ``url`` if its manifests are signed by ``public_key`` (minisign, the bundled
        one by default) and none is older than this one's; otherwise keep this one."""
        try:
            key = public_key or CHANNEL_KEY.read_text()
            files = await asyncio.to_thread(_download, url)
            for name in CHANNELS:
                _verify(key, files[f"{name}.json"], files[f"{name}.json.minisig"].decode())
            fresh = {channel: json.loads(files[f"{channel}.json"]) for channel in CHANNELS}
            for channel, doc in fresh.items():
                if doc["schema"] != SCHEMA:
                    raise CatalogError(f"The {channel} manifest is of another schema")
                # A replayed older manifest is the only harm a signed one can do; `expires_at` is ignored.
                if doc["issued_at"] < self.channels[channel]["issued_at"]:
                    raise CatalogError(f"The {channel} manifest is older than the one at hand")
        except Exception as error:
            log.info(f"Keeping the firmware catalog at hand, the channel's isn't usable: {error!r}")
            return False
        self.channels = fresh
        return True

    def image(self, name: str) -> str:
        """The host image ``name`` (``ghcr.io/majordom-systems/otbr``) at the digest the channel lists."""
        images = self.channels[self.channel]["images"]
        return next(f"{name}@{image['digest']}" for image in images if image["name"] == name)

    def usb_ids(self) -> set[tuple[str, str]]:
        return {
            (rule["vid"], rule["pid"])
            for board in self.boards.values()
            for rule in board.get("match", {}).get("usb", [])
        }

    def usb_board(self, path: str) -> str | None:
        """The board of the stick at ``path`` (``/dev/serial/by-id/usb-<vendor>_<product>_<serial>-if00``), by its
        product name; the longest matching name wins, so ``…Plus`` never takes a ``…Plus_V2``."""
        name = Path(path).name
        matches = [
            (len(product), key)
            for key, board in self.boards.items()
            for rule in board.get("match", {}).get("usb", [])
            for product in rule.get("product", [])
            if _names_product(name, product)
        ]
        return max(matches)[1] if matches else None

    def builds(self, board: str, channel: str, slot: str | None = None) -> dict[str, Build]:
        """The newest build on ``channel`` (dev lists the stable builds too) of each package the slots of ``board`` (or
        its ``slot``) list on that channel, by package, in their order."""
        return self._builds(self.channels[channel]["boards"].get(board, {}).get("slots", {}), channel, slot)

    def _builds(self, slots: Json, channel: str, slot: str | None = None) -> dict[str, Build]:
        found = {}
        for name, entry in slots.items():
            for package in entry.get("firmware", []) if slot in (None, name) else []:
                if newest := next(iter(self.channels[channel]["firmware"].get(package, [])), None):
                    serial, gbl = newest["serial"], newest["files"]["gbl"]
                    params = {"baud": serial["baud"], "flow_control": serial["flow"] != "none"}
                    found[package] = Build(
                        package, newest["version"], gbl["url"], gbl["sha256"], params, newest["protocol"]
                    )
        return found

    def wired_slots(self, entry: str, drivers: Sequence[UsbDriver]) -> list[Json]:
        """The slots wired to the host on the board ``entry``, each run by the driver of its ``default`` package's
        protocol with that build's serial settings: ``entry`` is a board of the catalog (``hub1-cm4``, ``hub1-cm4/r1``,
        ``majordom/hub1-cm4/r1``), taken from the hub's channel or else dev (which lists every board, prototypes too),
        or the path of a local ``board.toml`` (a hand-wired kit) that runs dev builds."""
        if entry.endswith(".toml"):
            board, channel = tomllib.loads(Path(entry).read_text()), "dev"
        else:
            channel = next((c for c in (self.channel, "dev") if self._board_key(entry, c)), "dev")
            key = self._board_key(entry, channel)
            board = self.channels[channel]["boards"].get(key or "", {})
        if not any("pins" in slot for slot in board.get("slots", {}).values()):
            raise CatalogError(f"No host-wired board {entry} in the firmware catalog")
        slots = []
        for name, slot in board["slots"].items():
            if "pins" not in slot:
                continue
            radio: dict[str, Any] = {"name": name, "path": slot["pins"]["uart"]}
            builds = self._builds({name: slot}, channel)
            if build := builds.get(slot.get("default", "")):
                driver, firmware = _driver(build.protocol, drivers)
                radio |= {"driver": driver, "firmware": firmware}
                params: dict[str, Any] = dict(build.params)
            elif builds:  # nothing pre-flashed: the driver identifies what runs
                radio["driver"], params = _driver(next(iter(builds.values())).protocol, drivers)[0], {}
            elif stock := slot.get("stock"):
                radio["driver"], params = stock["driver"], {"baud": stock["baud"]}
            else:
                raise CatalogError(f"{entry}/{name}: no build and no stock firmware")
            if reset := slot.get("reset"):
                params["reset_gpio"] = reset["gpio"]
            slots.append(radio | {"params": params})
        return slots

    def _board_key(self, board_id: str, channel: str) -> str | None:
        """The newest revision of ``board_id`` on ``channel``, by its full key or without its vendor or revision."""
        keys = [k for k in self.channels[channel]["boards"] if board_id in (k, k.split("/", 1)[1], k.split("/")[1])]
        return max(keys, default=None)


def _driver(protocol: str, drivers: Sequence[UsbDriver]) -> tuple[str, str]:
    """The driver handling ``protocol`` and its firmware speaking it."""
    for driver in drivers:
        if firmware := driver.protocols.get(protocol):
            return driver.name, firmware
    raise CatalogError(f"No driver handles the {protocol} protocol")


def _download(url: str) -> dict[str, bytes]:
    names = [f"{c}.json{s}" for c in CHANNELS for s in ("", ".minisig")]
    return {name: _fetch(f"{url.rstrip('/')}/{name}") for name in names}


def _fetch(url: str) -> bytes:
    with urllib.request.urlopen(url, timeout=30) as response:
        return response.read()


def _verify(public_key: str, data: bytes, signature: str):
    """Check a minisign signature: Ed25519 over the BLAKE2b-512 of ``data`` (``ED``) or over ``data`` itself (legacy
    ``Ed``), and the global signature over that signature and its trusted comment."""
    from cryptography.exceptions import InvalidSignature
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey

    key = base64.b64decode(public_key.strip().splitlines()[-1])
    _, sig_line, comment_line, global_line = signature.strip().splitlines()
    sig = base64.b64decode(sig_line)
    if len(key) != 42 or key[:2] != b"Ed" or len(sig) != 74 or sig[2:10] != key[2:10]:
        raise CatalogError("The signature isn't by the catalog's key")
    if sig[:2] == b"ED":
        digest = hashes.Hash(hashes.BLAKE2b(64))
        digest.update(data)
        data = digest.finalize()
    elif sig[:2] != b"Ed":
        raise CatalogError("Unknown minisign signature algorithm")
    comment = comment_line.removeprefix("trusted comment: ").encode()
    verifier = Ed25519PublicKey.from_public_bytes(key[10:])
    try:
        verifier.verify(sig[10:], data)
        verifier.verify(base64.b64decode(global_line), sig[10:] + comment)
    except InvalidSignature as error:
        raise CatalogError("Bad signature") from error


if __name__ == "__main__":  # refresh the offline fallback from the live channel, verified
    catalog = Catalog.read(OFFLINE_FALLBACK)
    if not asyncio.run(catalog.refresh()):
        raise SystemExit("The channel's catalog didn't verify: the offline fallback is unchanged")
    for name, doc in catalog.channels.items():
        (OFFLINE_FALLBACK / f"{name}.json").write_text(json.dumps(doc, indent=2) + "\n")


def _names_product(by_id_name: str, product: str) -> bool:
    """Whole words only: ``ConBee II`` doesn't match ``…_ConBee_III_<serial>``."""
    return re.search(rf"(?:^usb-|_){re.escape(product.replace(' ', '_'))}(?![0-9A-Za-z])", by_id_name) is not None
