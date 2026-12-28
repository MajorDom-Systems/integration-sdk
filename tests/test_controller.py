"""A minimal concrete controller exercises the framework end to end with test doubles."""

import hashlib
import inspect
import subprocess
import sys
from dataclasses import replace
from pathlib import Path
from uuid import UUID, uuid4, uuid5

import pytest
from factories import make_device_state
from pydantic import ValidationError

from majordom_integration_sdk import DeviceIdTakenError, ErrorAction, IntegrationError, NoSettings, Platform
from majordom_integration_sdk.controller import AbstractController, ControllerOutput, LoggingControllerOutput
from majordom_integration_sdk.controller.output import AnyController
from majordom_integration_sdk.imports import ImportMode, ImportPart, ImportSource
from majordom_integration_sdk.repository import DeviceRepositoryMemory
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import Device, DeviceState, Discovery, Parameter, ProvidedCredentials
from majordom_integration_sdk.schemas.event import DeviceParameterChange
from majordom_integration_sdk.testing import RecordingControllerOutput, build_test_platform


class _MinimalController(AbstractController[Device, Parameter]):
    name = "Example Protocol"

    @property
    def discoveries(self) -> dict[UUID, Discovery]:
        return {}

    async def start(self):
        pass

    async def stop(self):
        pass

    async def pair_device(
        self, discovery: Discovery, draft: DeviceState, credentials: ProvidedCredentials | None
    ) -> DeviceState:
        await self.check_device_id(self.device_uuid("serial-1"), draft)
        draft.physical_id = self.device_uuid("serial-1")
        return draft

    async def unpair(self, device: Device):
        pass

    async def identify(self, device: Device, seconds: int = 5):
        pass

    async def fetch(self, device: Device):
        pass

    async def send_command(self, command: DeviceCommand, device: Device, parameter: Parameter):
        pass


def test_key_and_uuid_helpers():
    controller = _MinimalController(build_test_platform())
    assert controller.key == "example-protocol"
    # Deterministic, namespaced, and hierarchical.
    device_uuid = controller.device_uuid("abc")
    assert controller.device_uuid("abc") == device_uuid
    assert controller.parameter_uuid(device_uuid, "p1") != device_uuid


@pytest.mark.parametrize("raw", ["AA:BB-cc", "aabbcc", "  aa bb\tcc\n", "a-a:b-b:c-c"])
def test_device_uuid_normalises_a_string(raw):
    controller = _MinimalController(build_test_platform())
    assert controller.device_uuid(raw) == controller.device_uuid("aabbcc")


@pytest.mark.parametrize("other", ["aa.bb.cc", "aa_bb_cc", "aa/bb/cc"])
def test_device_uuid_keeps_other_separators(other):
    controller = _MinimalController(build_test_platform())
    assert controller.device_uuid(other) != controller.device_uuid("aabbcc")


def test_device_uuid_strips_only_the_chars_given():
    controller = _MinimalController(build_test_platform())
    assert controller.device_uuid("aa.bb", strip=".") == controller.device_uuid("aabb")
    assert controller.device_uuid("aa:bb", strip="") != controller.device_uuid("aabb")


def test_device_uuid_takes_bytes_as_they_are():
    controller = _MinimalController(build_test_platform())
    mac = bytes.fromhex("aabbccddeeff")
    assert controller.device_uuid(mac) == uuid5(controller.integration_uuid(), mac)
    assert controller.device_uuid(b"AA") != controller.device_uuid(b"aa")
    assert controller.device_uuid(mac) != controller.device_uuid("aabbccddeeff")


def test_parameter_uuid_is_seeded_by_the_physical_id_and_normalised():
    controller = _MinimalController(build_test_platform())
    physical_id = controller.device_uuid("aabbcc")
    assert controller.parameter_uuid(physical_id, "On-Off") == controller.parameter_uuid(physical_id, "onoff")
    assert controller.parameter_uuid(physical_id, "On-Off") == uuid5(physical_id, "onoff")
    assert controller.parameter_uuid(physical_id, b"\x01") == uuid5(physical_id, b"\x01")


def test_its_documents_folder_is_its_own_under_the_platforms(tmp_path):
    controller = _MinimalController(build_test_platform(documents_root=tmp_path))
    assert controller.platform.documents_folder(controller) == tmp_path / "example-protocol"
    assert (tmp_path / "example-protocol").is_dir()


def test_after_a_factory_reset_it_forgets_its_radio_s_network_once(tmp_path):
    # a Z-Wave controller's nodes, an EZSP coordinator's network: the Hub before the reset held their keys
    controller = _MinimalController(replace(build_test_platform(documents_root=tmp_path), factory_reset=True))
    assert controller.platform.forgets_network(controller)

    controller.platform.network_forgotten(controller)

    assert not controller.platform.forgets_network(controller)  # the new one is kept, restarts and reboots alike


def test_a_hub_never_reset_keeps_its_radio_s_network(tmp_path):
    controller = _MinimalController(build_test_platform(documents_root=tmp_path))
    assert not controller.platform.forgets_network(controller)


LEAVES = """
from majordom_integration_sdk.testing import build_test_platform

for platform in (build_test_platform(), build_test_platform()):
    (platform.documents_root / "zigbee").mkdir()
    (platform.documents_root / "zigbee" / "app.db").write_text("devices")
    print(platform.documents_root)
"""


def test_a_platform_built_without_a_root_leaves_no_folder_behind():
    # a folder each, never removed, piled up in the temp folder run after run
    roots = subprocess.run([sys.executable, "-c", LEAVES], capture_output=True, text=True, check=True).stdout.split()
    assert len(set(roots)) == 2 and not any(Path(root).exists() for root in roots)


async def test_its_device_repository_holds_only_its_own_devices():
    controller = _MinimalController(build_test_platform())
    device = make_device_state(integration=controller.key)  # its slug, "example-protocol"
    async with controller.platform.device_repository(controller) as repo:
        await repo.save(device)
        stored = await repo.state(physical_id=device.physical_id)
        assert stored is not None and stored.id == device.id
        with pytest.raises(PermissionError):
            await repo.save(make_device_state(integration="Other"))


async def test_recording_output_captures_reports():
    controller = _MinimalController(build_test_platform())
    output = controller.output = RecordingControllerOutput()

    device = make_device_state()
    change = DeviceParameterChange(physical_id=device.physical_id, parameter_id=device.parameters[0].id, value=1)
    await output.controller_did_connect_device(controller, physical_id=device.physical_id)
    await output.controller_did_receive_events(controller, [change])

    assert output.connected_devices == [device.physical_id]
    assert output.events == [change]


def test_name_is_autoderived_from_class_name():
    """`name` defaults to the class name (CamelCase → spaced), overridable with an explicit `name`."""

    class HueController(AbstractController[Device, Parameter]):
        pass

    class ZigBeeController(AbstractController[Device, Parameter]):
        name = "ZigBee"  # override the "Zig Bee" default

    assert HueController.name == "Hue"
    assert HueController.slug() == "hue"
    assert ZigBeeController.name == "ZigBee"
    assert ZigBeeController.slug() == "zigbee"


async def test_the_pairing_window_opens_without_credentials():
    # the Hub broadcasts `start_pairing_window(duration)`: credentials are only for the one integration that needs them
    controller = _MinimalController(build_test_platform())
    await controller.start_pairing_window(5)


async def test_the_pairing_window_closes_as_a_no_op_by_default():
    # the Hub tells a closable window by the override: the default must be safe to call anyway
    controller = _MinimalController(build_test_platform())
    await controller.stop_pairing_window()


async def test_changed_settings_restart_it_unless_handled_and_the_platform_facts_dont():
    controller = _MinimalController(build_test_platform())
    assert await controller.settings_did_change(NoSettings()) is False
    assert await controller.platform_facts_did_change(build_test_platform(region="Europe")) is True


async def test_a_test_platform_holds_the_facts_given_and_its_store_every_device():
    store: dict = {}
    platform = build_test_platform(region="Europe", thread_dataset="0e08", store=store)
    controller = _MinimalController(platform)
    async with platform.device_repository(controller) as repo:
        await repo.save(make_device_state(integration=controller.key))

    assert (platform.region, platform.wifi, platform.thread_dataset) == ("Europe", None, "0e08")
    async with DeviceRepositoryMemory(store=store).session() as everything:
        assert [device.integration for device in await everything.get_all()] == ["example-protocol"]


def test_the_output_annotations_evaluate():
    """A host reads them, e.g. the Hub's null output: each names the controller it hears from."""
    for output in (ControllerOutput, LoggingControllerOutput):
        for name, method in inspect.getmembers(output, inspect.isfunction):
            if name.startswith("controller_did_"):
                assert inspect.get_annotations(method, eval_str=True)["controller"] is AnyController, name


def _discovery(controller: AbstractController) -> Discovery:
    return Discovery(
        id=uuid4(),
        integration=controller.key,
        expected_credentials_options=[],
        transport="wifi",
        device_manufacturer=None,
        device_name="Lamp",
        device_category=None,
        device_icon=None,
    )


async def test_pairing_fills_and_returns_the_draft_without_saving_it():
    store: dict = {}
    controller = _MinimalController(build_test_platform(store=store))
    discovery = _discovery(controller)
    draft = make_device_state(id=discovery.id, integration=controller.key)

    device = await controller.pair_device(discovery, draft, None)

    assert device is draft and device.physical_id == controller.device_uuid("serial-1")
    assert store == {}


async def test_the_physical_id_held_by_another_record_is_taken():
    store: dict = {}
    platform = build_test_platform(store=store)
    controller = _MinimalController(platform)
    taken = controller.device_uuid("serial-1")
    async with platform.device_repository(controller) as repo:
        old = make_device_state(physical_id=taken, integration=controller.key, name="Old lamp")
        await repo.save(old)
    store[old.id]["is_paired"] = False
    discovery = _discovery(controller)

    with pytest.raises(DeviceIdTakenError) as raised:
        await controller.pair_device(discovery, make_device_state(id=discovery.id, integration=controller.key), None)

    error = raised.value
    assert (error.physical_id, error.device_id, error.name, error.is_paired) == (taken, old.id, "Old lamp", False)


async def test_the_record_paired_onto_is_not_another():
    store: dict = {}
    platform = build_test_platform(store=store)
    controller = _MinimalController(platform)
    picked = make_device_state(physical_id=controller.device_uuid("serial-1"), integration=controller.key)
    async with platform.device_repository(controller) as repo:
        await repo.save(picked)

    device = await controller.pair_device(_discovery(controller), picked, None)

    assert device.id == picked.id and device.physical_id == picked.physical_id


def test_the_hub_id_is_read_only(device_state):
    with pytest.raises(ValidationError):
        device_state.id = uuid4()


async def test_library_mode_takes_every_id_for_free():
    controller = _MinimalController(Platform(documents_root=Path(".")))
    await controller.check_device_id(uuid4(), make_device_state())


def test_the_device_state_type_defaults_to_device_state():
    assert _MinimalController(build_test_platform()).device_state_type is DeviceState


async def test_a_controller_without_imports_refuses_a_blob(tmp_path):
    controller = _MinimalController(build_test_platform(documents_root=tmp_path))
    source = ImportSource.of(b"{}")
    with pytest.raises(NotImplementedError):
        await controller.import_inspect(source)
    with pytest.raises(NotImplementedError):
        await controller.import_data(source, [ImportPart("network", "Network")], ImportMode.REPLACE)


def test_an_import_source_is_identified_by_its_hash_and_size():
    source = ImportSource.of(b"backup")
    assert (source.id, source.size) == (hashlib.sha256(b"backup").hexdigest(), 6)


def test_an_error_carries_the_actions_the_user_can_resolve_it_with():
    error = IntegrationError(
        "channel", "Thread and Zigbee are on different channels", actions=(ErrorAction("move", "Move"),)
    )
    assert [action.id for action in error.actions] == ["move"]
    assert IntegrationError("down", "It is down").actions == ()


async def test_a_controller_without_actions_refuses_one(tmp_path):
    controller = _MinimalController(build_test_platform(documents_root=tmp_path))
    with pytest.raises(LookupError):
        await controller.perform_error_action("channel", "move")
