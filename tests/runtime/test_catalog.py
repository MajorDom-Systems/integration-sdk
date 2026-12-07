import base64
import hashlib
import json
import os
import shutil
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from cryptography.hazmat.primitives import hashes
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat

from majordom_integration_sdk.peripherals import Endpoint
from majordom_integration_sdk.runtime import (
    OS_FIXED_BOARDS,
    Catalog,
    FixedRadio,
    Silabs,
    ZWave,
    fixed_radios,
    read_fixed_boards,
)
from majordom_integration_sdk.runtime.peripherals.hardware import catalog as module
from majordom_integration_sdk.runtime.peripherals.hardware.catalog import CatalogError

SKYCONNECT = "/dev/serial/by-id/usb-Nabu_Casa_SkyConnect_v1.0_0-if00-port0"
ZBT1 = "/dev/serial/by-id/usb-Nabu_Casa_Home_Assistant_Connect_ZBT-1_9e2adbd75b8beb119fe564a0f320645d-if00-port0"
DONGLE_P = "/dev/serial/by-id/usb-ITead_Sonoff_Zigbee_3.0_USB_Dongle_Plus_0001-if00-port0"
NABUCASA = "https://github.com/NabuCasa/silabs-firmware-builder/releases/download/v2026.02.23"
MULTIPROTOCOL = "ghcr.io/majordom-systems/multiprotocol"
PINNED = f"{MULTIPROTOCOL}@sha256:fffea529bd55890843ec6baa304baa0a3d486bd2150d988ce326b7a2eae8b151"

#: What the SDK hardcoded before the catalog: the USB ids it opened unasked.
OLD_RADIO_USB_IDS = {
    ("10c4", "ea60"),
    ("10c4", "8a2a"),
    ("1a86", "55d4"),
    ("0658", "0200"),
    ("1cf1", "0030"),
    ("0403", "6015"),
    ("0451", "16a8"),
}

PROTO = {
    "name": "proto",
    "slots": {
        "mg26": {
            "label": "MGM260P (EFR32MG26)",
            "pins": {"uart": "/dev/ttyAMA3"},
            "reset": {"gpio": "gpiochip0:23"},
            "firmware": ["mg26-multipan-pa04-pa05"],
            "default": "mg26-multipan-pa04-pa05",
        },
        "zwave": {"label": "ZGM230S", "pins": {"uart": "/dev/ttyAMA4"}, "stock": {"driver": "zwave", "baud": 115200}},
    },
}
MULTIPAN = {
    "package": "mg26-multipan-pa04-pa05",
    "version": "1.0.0",
    "protocol": "silabs-cpc",
    "serial": {"baud": 115200, "flow": "none"},
    "files": {"gbl": {"url": "https://example/mp.gbl", "sha256": "a" * 64, "size": 1}},
}


# Offline fallback and parity with the hardcoded data it replaced


def test_the_offline_fallback_knows_every_radio_usb_id_the_sdk_did():
    assert Catalog.default().usb_ids() == OLD_RADIO_USB_IDS


def test_the_offline_fallback_pins_the_host_images_the_sdk_did():
    catalog = Catalog.default()
    assert catalog.image(MULTIPROTOCOL) == PINNED
    assert catalog.image("ghcr.io/majordom-systems/otbr") == (
        "ghcr.io/majordom-systems/otbr@sha256:463c0c141db00113d81fe29008aac8f21a165068c71a4e92c1e39a729fc5d915"
    )


def test_a_skyconnect_is_offered_the_mirrored_nabucasa_builds_on_the_dev_channel_only():
    silabs = Silabs()
    assert silabs.flashable(SKYCONNECT, "stable") == []
    assert silabs.flashable(SKYCONNECT, "dev") == ["zigbee-ncp", "thread-rcp"]
    assert silabs.flashable(ZBT1, "dev") == ["zigbee-ncp", "thread-rcp"]
    builds = silabs.catalog.builds("nabucasa/skyconnect", "dev")
    zigbee, thread = builds["skyconnect-zigbee"], builds["skyconnect-thread"]
    assert (zigbee.version, zigbee.protocol, thread.version, thread.protocol) == ("7.5.1", "ezsp", "2.7.2", "spinel")
    assert zigbee.url == f"{NABUCASA}/skyconnect_zigbee_ncp_7.5.1.0.gbl"
    assert zigbee.sha256 == "5b9221fc1decb687cfe822de119443db06728a53a7ce465c7a14ef73c8e146ad"
    assert thread.sha256 == "15c70a4a235ccb8a086a29cb9f073d1f9346bf2ea0bca34fb6239ab9c9fe4ca2"


def test_drivers_take_the_builds_of_the_protocols_they_handle():
    assert Silabs().protocols == {"ezsp": "zigbee-ncp", "spinel": "thread-rcp", "silabs-cpc": "multipan-rcp"}
    assert ZWave().protocols == {"zwave-serial-api": "zwave-serial-api"}


def test_an_identify_only_or_unknown_stick_is_offered_nothing():
    assert Silabs().catalog.usb_board(DONGLE_P) == "sonoff/zbdongle-p"
    assert Silabs().flashable(DONGLE_P, "dev") == []
    assert Silabs().flashable("/dev/serial/by-id/usb-1a86_ZBDongle-E-if00", "dev") == []


def test_a_firmwares_serial_settings_are_its_boards_build_ones_or_the_drivers():
    silabs = Silabs()
    assert silabs.serves("zigbee-ncp", SKYCONNECT) == [
        Endpoint("zigbee", "ezsp", SKYCONNECT, params={"baud": 115200, "flow_control": True})
    ]
    assert silabs.serves("thread-rcp", SKYCONNECT)[0].params == {"baud": 460800, "flow_control": True}
    assert silabs.serves("multipan-rcp", "/dev/ttyAMA3", {"baud": 115200, "flow_control": False})[0].params == {
        "baud": 115200,
        "flow_control": False,
    }


async def test_flashing_downloads_the_catalogs_build_and_checks_it(tmp_path, monkeypatch):
    from majordom_integration_sdk.runtime.peripherals.hardware import drivers

    data, ran = b"gbl", []
    build = {"url": "https://example/sky.gbl", "sha256": hashlib.sha256(data).hexdigest(), "size": 3}
    boards = json.loads(json.dumps(Catalog.default().boards))
    boards["nabucasa/skyconnect"]["slots"]["radio"]["firmware"].append(MULTIPAN["package"])
    doc = _channel("dev", [{**MULTIPAN, "files": {"gbl": build}}], boards)
    catalog = Catalog({"stable": _channel("stable", [], boards), "dev": doc})

    class Response:
        def read(self) -> bytes:
            return data

    async def flasher(path: str, *args: str) -> str:
        ran.append(args)
        return ""

    monkeypatch.setattr(drivers.urllib.request, "urlopen", lambda url, timeout: Response())
    monkeypatch.setattr(drivers, "_flasher", flasher)
    await Silabs(catalog).flash(SKYCONNECT, "multipan-rcp", "dev", tmp_path)
    assert ran == [("flash", "--firmware", str(tmp_path / "sky.gbl"))]
    with pytest.raises(ValueError, match="No multipan-rcp"):
        await Silabs(catalog).flash(SKYCONNECT, "multipan-rcp", "stable", tmp_path)


# Overrides


def test_the_env_points_at_a_local_catalog(tmp_path, monkeypatch):
    shutil.copytree(module.OFFLINE_FALLBACK, tmp_path, dirs_exist_ok=True)
    stable = json.loads((tmp_path / "stable.json").read_text())
    stable["boards"]["majordom/proto-hub1-cm4-devkits/r1"] = PROTO
    (tmp_path / "stable.json").write_text(json.dumps(stable))
    monkeypatch.setenv(module.CATALOG_ENV, str(tmp_path))
    assert "majordom/proto-hub1-cm4-devkits/r1" in Catalog.default().boards
    monkeypatch.delenv(module.CATALOG_ENV)
    assert "majordom/proto-hub1-cm4-devkits/r1" not in Catalog.default().boards


def test_the_hubs_channel_picks_the_boards_and_images_and_a_radios_its_builds(monkeypatch):
    stable_boards = {"nabucasa/skyconnect": Catalog.default().boards["nabucasa/skyconnect"]}
    dev_boards = {**stable_boards, "majordom/proto-hub1-cm4-devkits/r1": PROTO}
    stable = _channel("stable", [], stable_boards, images=[_image("sha256:" + "a" * 64)])
    dev = _channel("dev", [MULTIPAN], dev_boards, images=[_image("sha256:" + "b" * 64)])
    hub = Catalog({"stable": stable, "dev": dev})
    assert "majordom/proto-hub1-cm4-devkits/r1" not in hub.boards and hub.image(MULTIPROTOCOL).endswith("a" * 64)
    assert list(hub.builds("majordom/proto-hub1-cm4-devkits/r1", "dev")) == [MULTIPAN["package"]]
    assert hub.builds("majordom/proto-hub1-cm4-devkits/r1", "stable") == {}  # not a board of stable
    lab = Catalog({"stable": stable, "dev": dev}, "dev")
    assert "majordom/proto-hub1-cm4-devkits/r1" in lab.boards and lab.image(MULTIPROTOCOL).endswith("b" * 64)
    monkeypatch.setenv(module.CHANNEL_ENV, "dev")
    assert Catalog.default().channel == "dev"
    with pytest.raises(CatalogError, match="No such channel"):
        Catalog({"stable": stable, "dev": dev}, "beta")


# Refresh from the signed channel


@pytest.fixture
def channel(monkeypatch) -> dict:
    """The channel served: its files and the public key signing them."""
    key, key_id = Ed25519PrivateKey.generate(), os.urandom(8)
    public = key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw)
    boards, images = {**Catalog.default().boards, "x/new": PROTO}, [_image(f"sha256:{'b' * 64}")]
    files: dict = {}
    for name in ("stable", "dev"):
        doc = json.dumps(_channel(name, [], boards, images=images)).encode()
        files |= {f"{name}.json": doc, f"{name}.json.minisig": _sign(key, key_id, doc).encode()}
    served = {
        "files": files,
        "key": f"untrusted comment: test\n{_b64(b'Ed' + key_id + public)}\n",
        "sign": lambda data: _sign(key, key_id, data).encode(),
    }
    monkeypatch.setattr(module, "_fetch", lambda url: files[url.rsplit("/", 1)[1]])
    return served


async def test_a_signed_channel_replaces_the_catalog(channel):
    catalog = Catalog.default()
    assert await catalog.refresh("https://example/v1", channel["key"])
    assert "x/new" in catalog.boards
    assert catalog.image(MULTIPROTOCOL) == f"{MULTIPROTOCOL}@sha256:{'b' * 64}"


@pytest.mark.parametrize("tamper", ["signature", "key", "older", "schema", "offline"])
async def test_a_channel_that_doesnt_verify_leaves_the_catalog_as_it_was(channel, monkeypatch, tamper):
    files = channel["files"]
    match tamper:
        case "signature":
            files["dev.json"] = files["dev.json"].replace(b'"dev"', b'"Dev"')
        case "key":
            channel["key"] = f"untrusted comment: other\n{_b64(b'Ed' + os.urandom(40))}\n"
        case "older":  # a replay of a manifest older than the one at hand
            bundled = datetime.fromisoformat(Catalog.default().channels["stable"]["issued_at"])
            doc = json.dumps(_channel("stable", [], {}, bundled - timedelta(seconds=1))).encode()
            files |= {"stable.json": doc, "stable.json.minisig": channel["sign"](doc)}
        case "schema":  # the old layout: boards and images in files of their own
            doc = json.dumps(_channel("stable", [], {}) | {"schema": 1}).encode()
            files |= {"stable.json": doc, "stable.json.minisig": channel["sign"](doc)}
        case "offline":
            monkeypatch.setattr(module, "_fetch", lambda url: (_ for _ in ()).throw(OSError("down")))
    catalog = Catalog.default()
    assert not await catalog.refresh("https://example/v1", channel["key"])
    assert catalog.boards == Catalog.default().boards
    assert catalog.image(MULTIPROTOCOL) == PINNED  # a hub offline still starts its radio stack


@pytest.mark.parametrize("change", ["same issue", "no expiry", "expired"])
async def test_a_channel_as_new_as_the_catalog_is_taken_whatever_its_expiry(channel, change):
    stable = _channel("stable", [], {**Catalog.default().boards, "x/new": PROTO})
    match change:
        case "same issue":
            stable["issued_at"] = Catalog.default().channels["stable"]["issued_at"]
        case "no expiry":
            del stable["expires_at"]
        case "expired":
            stable["expires_at"] = "2026-01-01T00:00:00Z"
    doc = json.dumps(stable).encode()
    channel["files"] |= {"stable.json": doc, "stable.json.minisig": channel["sign"](doc)}
    catalog = Catalog.default()
    assert await catalog.refresh("https://example/v1", channel["key"])
    assert "x/new" in catalog.boards


async def test_a_refreshed_catalog_takes_no_channel_older_than_the_one_it_took(channel):
    catalog = Catalog.default()
    assert await catalog.refresh("https://example/v1", channel["key"])
    doc = json.dumps(_channel("dev", [], {}, datetime.now(UTC) - timedelta(minutes=5))).encode()
    channel["files"] |= {"dev.json": doc, "dev.json.minisig": channel["sign"](doc)}
    assert not await catalog.refresh("https://example/v1", channel["key"])
    assert "x/new" in catalog.channels["dev"]["boards"]


async def test_a_channel_not_signed_by_the_bundled_key_keeps_the_offline_fallback(channel):
    assert not await Catalog.default().refresh("https://example/v1")


def test_the_minisign_verifier_rejects_a_bad_global_signature():
    key, key_id = Ed25519PrivateKey.generate(), b"12345678"
    public = f"c\n{_b64(b'Ed' + key_id + key.public_key().public_bytes(Encoding.Raw, PublicFormat.Raw))}"
    signature = _sign(key, key_id, b"data")
    module._verify(public, b"data", signature)
    with pytest.raises(CatalogError):
        module._verify(public, b"data", signature.replace("trusted comment: t", "trusted comment: u"))


# Fixed boards: the boards wired to the host, named by the OS image


def test_no_fixed_boards_without_the_os_images_list(tmp_path):
    assert read_fixed_boards(tmp_path / "fixed-boards") == []
    assert Path("/etc/majordom/fixed-boards") == OS_FIXED_BOARDS
    assert fixed_radios([]) == []


def test_the_os_images_list_names_catalog_boards_and_local_board_tomls(tmp_path):
    listed = tmp_path / "fixed-boards"
    listed.write_text("# the hub\nmajordom/proto-hub1-cm4-devkits/r1\n\n  kit.toml  \n/opt/audio.toml\n")
    assert read_fixed_boards(listed) == [
        "majordom/proto-hub1-cm4-devkits/r1",
        str(tmp_path / "kit.toml"),
        "/opt/audio.toml",
    ]


def test_a_catalog_board_runs_its_slots_from_the_channel():
    catalog = _proto_catalog()
    assert fixed_radios(["proto-hub1-cm4-devkits"], catalog) == PROTO_RADIOS
    assert fixed_radios(["majordom/proto-hub1-cm4-devkits/r1"], catalog) == PROTO_RADIOS
    assert ("10c4", "ea60") in catalog.usb_ids() and catalog.usb_board(SKYCONNECT) == "nabucasa/skyconnect"
    with pytest.raises(CatalogError, match="No host-wired board"):
        fixed_radios(["skyconnect"], catalog)


def test_a_local_board_toml_runs_like_a_catalog_board(tmp_path):
    kit = tmp_path / "kit.toml"
    reset = 'reset = { gpio = "gpiochip0:23" }\ndefault = "mg26-multipan-pa04-pa05"\n'
    kit.write_text(f'name = "kit"\n[slots.mg26]\n{MG26_TOML}{reset}')
    assert fixed_radios([str(kit)], _proto_catalog()) == PROTO_RADIOS[:1]


def test_boards_combine_unless_they_share_a_pin_or_a_slot_name(tmp_path):
    audio, clash, twin = tmp_path / "audio.toml", tmp_path / "clash.toml", tmp_path / "twin.toml"
    audio.write_text(f'name = "audio"\n[slots.audio]\n{MG26_TOML.replace("ttyAMA3", "ttyAMA5")}')
    clash.write_text(f'name = "clash"\n[slots.extra]\n{MG26_TOML.replace("ttyAMA3", "ttyAMA4")}')
    twin.write_text(f'name = "twin"\n[slots.zwave]\n{MG26_TOML.replace("ttyAMA3", "ttyAMA6")}')
    catalog = _proto_catalog()
    radios = fixed_radios(["proto-hub1-cm4-devkits", str(audio)], catalog)
    assert radios == [*PROTO_RADIOS, FixedRadio("audio", "/dev/ttyAMA5", "silabs", None, {})]
    with pytest.raises(CatalogError, match="/dev/ttyAMA4"):
        fixed_radios(["proto-hub1-cm4-devkits", str(clash)], catalog)
    with pytest.raises(CatalogError, match="zwave"):
        fixed_radios(["proto-hub1-cm4-devkits", str(twin)], catalog)


MG26_TOML = 'pins = { uart = "/dev/ttyAMA3" }\nfirmware = ["mg26-multipan-pa04-pa05"]\n'


def _proto_catalog() -> Catalog:
    """The proto board on dev only, as the firmware repo lists it."""
    boards = Catalog.default().boards
    dev = {**boards, "majordom/proto-hub1-cm4-devkits/r1": PROTO}
    return Catalog({"stable": _channel("stable", [], dict(boards)), "dev": _channel("dev", [MULTIPAN], dev)})


PROTO_RADIOS = [
    FixedRadio(
        "mg26",
        "/dev/ttyAMA3",
        "silabs",
        "multipan-rcp",
        {"baud": 115200, "flow_control": False, "reset_gpio": "gpiochip0:23"},
    ),
    FixedRadio("zwave", "/dev/ttyAMA4", "zwave", None, {"baud": 115200}),
]


def _channel(
    name: str, items: list[dict], boards: dict, issued: datetime | None = None, images: list[dict] | None = None
) -> dict:
    """A channel document as the firmware repo's manifest_gen writes it."""
    issued = issued or datetime.now(UTC)
    firmware: dict = {}
    for item in items:
        firmware.setdefault(item["package"], []).append(item)
    return {
        "schema": 2,
        "channel": name,
        "issued_at": issued.strftime("%Y-%m-%dT%H:%M:%SZ"),
        "expires_at": (issued + timedelta(days=90)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        "policy": {"downgrade": name == "dev"},
        "firmware": firmware,
        "boards": boards,
        "images": images or [],
    }


def _image(digest: str) -> dict:
    return {"name": MULTIPROTOCOL, "tag": "sisdk", "digest": digest, "platforms": ["linux/arm64", "linux/amd64"]}


def _sign(key: Ed25519PrivateKey, key_id: bytes, data: bytes, comment: str = "t") -> str:
    """A minisign signature (prehashed, ``ED``)."""
    digest = hashes.Hash(hashes.BLAKE2b(64))
    digest.update(data)
    signature = key.sign(digest.finalize())
    trusted = key.sign(signature + comment.encode())
    return f"untrusted comment: test\n{_b64(b'ED' + key_id + signature)}\ntrusted comment: {comment}\n{_b64(trusted)}\n"


def _b64(data: bytes) -> str:
    return base64.b64encode(data).decode()


def test_identify_only_sticks_of_shared_usb_ids_are_told_apart_by_product():
    catalog = Catalog.default()
    prefix = "/dev/serial/by-id/usb-"
    assert catalog.usb_board(f"{prefix}ITEAD_SONOFF_Zigbee_3.0_USB_Dongle_Plus_V2_1-if00") == "sonoff/zbdongle-e"
    assert catalog.usb_board(DONGLE_P) == "sonoff/zbdongle-p"
    assert catalog.usb_board(f"{prefix}dresden_elektronik_ConBee_III_DE1-if00-port0") == "dresden/conbee-iii"
    assert catalog.usb_board(f"{prefix}Silicon_Labs_HubZ_Smart_Home_Controller_C0F0-if01-port0") == "nortek/husbzb-1"
    assert catalog.usb_board(f"{prefix}Silicon_Labs_Zooz_ZST10\u00a0700_Z-Wave_Stick_0001-if00-port0") == "zooz/zst10"
