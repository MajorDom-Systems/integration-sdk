"""Exercises the interactive CLI's controller-driving core (`_CliSession`) against a fake
controller wired with the offline test platform — no REPL, no network. The typer-shell
wiring on top is a thin layer over these same calls."""

from __future__ import annotations

import asyncio
from unittest.mock import AsyncMock
from uuid import UUID, uuid4

import pytest

from majordom_integration_sdk import Endpoint, IntegrationError, Need, Peripherals
from majordom_integration_sdk.controller import AbstractController
from majordom_integration_sdk.dev.cli import _CliControllerOutput, _CliSession, _print
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import (
    CredentialsType,
    Device,
    DeviceState,
    Discovery,
    ProvidedCredentials,
)
from majordom_integration_sdk.schemas.event import DeviceParameterChange
from majordom_integration_sdk.schemas.notification import Notification, NotificationType
from majordom_integration_sdk.schemas.parameter import (
    ParameterDataType,
    ParameterRole,
    ParameterState,
    ParameterVisibility,
)
from majordom_integration_sdk.testing import build_test_platform

INTEGRATION = "Fake"


def _param(role: ParameterRole = ParameterRole.control) -> ParameterState:
    return ParameterState(
        id=uuid4(),
        name="On",
        data_type=ParameterDataType.bool,
        role=role,
        visibility=ParameterVisibility.user,
        integration_data=None,
    )


class FakeController(AbstractController):
    """Minimal controller: pairing gives the device its identity, fetching reads its one parameter; every other
    method just records that it was called with the resolved object."""

    name = INTEGRATION

    def __init__(self, dependencies, *, param_role: ParameterRole = ParameterRole.control):
        super().__init__(dependencies)
        self._discoveries: dict[UUID, Discovery] = {}
        self._param_role = param_role
        self.paired: list[UUID] = []
        self.sent: list[tuple] = []
        self.identified: list[UUID] = []
        self.fetched: list[UUID] = []
        self.unpaired: list[UUID] = []
        self._parameters: dict[UUID, ParameterState] = {}  # by physical id: the same one on every read

    @property
    def discoveries(self) -> dict[UUID, Discovery]:
        return self._discoveries

    async def start(self):
        pass

    async def stop(self):
        pass

    async def pair_device(
        self, discovery: Discovery, draft: DeviceState, credentials: ProvidedCredentials | None
    ) -> DeviceState:
        draft.physical_id = uuid4()
        draft.available = True
        self.paired.append(draft.physical_id)
        return draft

    async def unpair(self, device: Device):
        self.unpaired.append(device.physical_id)

    async def identify(self, device: Device, seconds: int = 5):
        self.identified.append(device.physical_id)

    async def fetch(self, device: Device) -> DeviceState:
        self.fetched.append(device.physical_id)
        parameter = self._parameters.setdefault(device.physical_id, _param(self._param_role))
        return DeviceState(**device.model_dump(), parameters=[parameter])

    async def send_command(self, command: DeviceCommand, device: Device, parameter):
        self.sent.append((command.device_id, command.parameter_id, command.value))


def _discovery() -> Discovery:
    return Discovery(
        id=uuid4(),
        integration=INTEGRATION,
        expected_credentials_options=[CredentialsType.none],
        transport="test",
        device_manufacturer=None,
        device_name="Bulb",
        device_category=None,
        device_icon=None,
    )


@pytest.fixture
def session_and_controller():
    deps = build_test_platform()
    controller = FakeController(deps)
    return _CliSession(controller), controller


async def test_pair_list_control_unpair_flow(session_and_controller):
    session, controller = session_and_controller

    discovery = _discovery()
    controller.discoveries[discovery.id] = discovery

    # pair -> persists the filled draft, then reports it connected, fetches it and saves what it read, as the Hub does
    device_id = await session.pair(discovery.id, "none", "")
    assert device_id in controller.paired
    assert controller.fetched == [device_id]

    # devices -> lists it
    devices = await session.list_devices()
    assert [d.physical_id for d in devices] == [device_id]

    # device -> shows its (single control) parameter
    state = await session.device_state(device_id)
    assert state is not None
    assert len(state.parameters) == 1
    parameter = state.parameters[0]
    assert parameter.role == ParameterRole.control

    # control -> resolves device+parameter and reaches the controller
    assert await session.control(device_id, parameter.id, True) == "Command sent"
    assert controller.sent == [(devices[0].id, parameter.id, True)]  # the command carries the Hub's id

    # identify / fetch reach the controller with the resolved device
    assert await session.identify(device_id) is True
    assert await session.fetch(device_id) is True
    assert controller.identified == [device_id]
    assert controller.fetched == [device_id, device_id]

    # unpair
    assert await session.unpair(device_id) is True
    assert controller.unpaired == [device_id]


async def test_pair_unknown_discovery_returns_none(session_and_controller):
    session, _ = session_and_controller
    assert await session.pair(uuid4()) is None


async def test_a_pairing_window_opens_and_closes(session_and_controller):
    session, controller = session_and_controller
    controller.start_pairing_window = AsyncMock()
    controller.stop_pairing_window = AsyncMock()

    await session.pair_window(30)
    await session.stop_pair_window()

    controller.start_pairing_window.assert_awaited_once_with(30)
    controller.stop_pairing_window.assert_awaited_once_with()


async def test_actions_on_missing_device(session_and_controller):
    session, controller = session_and_controller
    missing = uuid4()
    assert (await session.control(missing, uuid4(), True)).startswith("No device")
    assert await session.identify(missing) is False
    assert await session.fetch(missing) is False
    assert await session.unpair(missing) is False
    assert controller.sent == controller.identified == []


async def test_control_rejects_non_control_parameter():
    deps = build_test_platform()
    controller = FakeController(deps, param_role=ParameterRole.sensor)
    session = _CliSession(controller)

    discovery = _discovery()
    controller.discoveries[discovery.id] = discovery
    device_id = await session.pair(discovery.id)
    parameter = (await session.device_state(device_id)).parameters[0]

    message = await session.control(device_id, parameter.id, True)
    assert "not controllable" in message
    assert controller.sent == []  # never reached the controller


async def test_output_delegate_persists_event_values():
    deps = build_test_platform()
    controller = FakeController(deps)
    session = _CliSession(controller)

    discovery = _discovery()
    controller.discoveries[discovery.id] = discovery
    device_id = await session.pair(discovery.id)
    parameter = (await session.device_state(device_id)).parameters[0]

    output = _CliControllerOutput()
    await output.controller_did_receive_events(
        controller, [DeviceParameterChange(physical_id=device_id, parameter_id=parameter.id, value=True)]
    )

    async with controller.platform.device_repository(controller) as repo:
        stored = await repo.get_parameter_state(physical_id=device_id, parameter_id=parameter.id)
    assert stored is not None
    assert stored.value  # a (non-empty, encoded) value was written back by the event


async def test_output_delegate_prints_reported_and_resolved_errors(capsys):
    output, controller = _CliControllerOutput(), FakeController(build_test_platform())

    await output.controller_did_encounter_error(controller, IntegrationError("stick-unplugged", "Re-plug it"))
    await output.controller_did_resolve_error(controller, "stick-unplugged")

    out = capsys.readouterr().out
    assert "[error] stick-unplugged: Re-plug it" in out and out.rstrip().endswith("[error resolved] stick-unplugged")


async def test_output_delegate_prints_notifications(capsys):
    output, controller = _CliControllerOutput(), FakeController(build_test_platform())
    notification = Notification(message="Firmware update available", type=NotificationType.warning)
    await output.controller_did_emit_notification(controller, notification)
    assert "[notification] warning/normal: Firmware update available" in capsys.readouterr().out


def test_prompt_safe_print_is_a_noop_safe_call(capsys):
    # Not a TTY under pytest, so _print falls back to a plain print (no escape codes leaking).
    _print("hello", "world")
    out = capsys.readouterr().out
    assert "hello" in out and "world" in out
    assert "\x1b[" not in out  # no cursor-magic when stdout isn't a terminal


def test_run_cli_is_lazily_exported():
    from majordom_integration_sdk import dev

    assert callable(dev.run_cli)


def test_capturing_handler_buffers_then_dumps(capsys):
    import logging

    from majordom_integration_sdk.dev.cli import _CapturingHandler

    handler = _CapturingHandler()
    handler.setFormatter(logging.Formatter("%(levelname)s %(message)s"))
    log = logging.getLogger("test.capture")
    log.addHandler(handler)
    log.setLevel(logging.DEBUG)
    log.propagate = False

    log.warning("chatty controller noise")

    # buffered, not printed — the TUI stays clean during the session
    assert capsys.readouterr().err == ""
    assert len(handler.records) == 1

    # dumped to stderr on exit for debugging
    handler.dump()
    err = capsys.readouterr().err
    assert "chatty controller noise" in err
    assert "captured logs" in err


# --- needs ---------------------------------------------------------------------------------


class _ZigbeeController(FakeController):
    name = "Fake Zigbee"
    needs = [Need("zigbee", ["ezsp", "znp"]), Need("ble", ["bluez"], is_required=False)]


@pytest.fixture
async def needs_session(tmp_path):
    from majordom_integration_sdk.dev import Runner, build_runtime
    from majordom_integration_sdk.runtime.peripherals.services.builtin import silabs_multiprotocol
    from majordom_integration_sdk.testing import FakeBLERouter, FakeBLESource, FakeCompose, FakePeripheral

    adapter = FakePeripheral(
        "bluetooth-adapters", provides=[Endpoint("ble", "bluez", "hci0", instance=FakeBLESource())]
    )
    matter = FakePeripheral("matter", [Need("ble", ["router"])])  # runs the router: it takes the adapter
    controller = _ZigbeeController(build_test_platform())
    runtime = build_runtime(
        [controller],
        tmp_path / "runtime",
        runtime_peripherals=[adapter, FakeCompose(), silabs_multiprotocol(), FakeBLERouter(), matter],
        platform=controller.platform,
    )
    runner = Runner(controller, runtime)
    await runner.start()
    yield _CliSession(controller, runtime), runner
    await runner.stop()


async def _until_running(runner, is_running: bool = True):
    async with asyncio.timeout(2):
        while runner.is_running != is_running:
            await asyncio.sleep(0.01)


async def test_needs_show_what_is_unbound_and_why(needs_session):
    session, runner = needs_session
    assert session.needs() == [
        "zigbee/ezsp|znp  unbound: need zigbee/ezsp|znp: silabs-multiprotocol can't run (need multipan/silabs-cpc: "
        "nothing offers it)",
        "ble/bluez (optional)  unbound: need ble/bluez: every provider taken by ble-router"
        ' — use Need("ble", ["router"])',
    ]
    assert not runner.is_running


async def test_a_pinned_endpoint_binds_the_need_and_starts_the_integration(needs_session):
    session, runner = needs_session
    await session.pin("zigbee", "socket://192.168.1.5:6638")  # the need's first dialect

    assert session.needs()[0] == "zigbee/ezsp|znp  -> socket://192.168.1.5:6638  by pinned"
    await _until_running(runner)
    assert runner.controller.peripherals.endpoint("zigbee") == Endpoint(
        "zigbee", "ezsp", "socket://192.168.1.5:6638", is_shared=True
    )

    await session.unpin("zigbee")
    assert session.needs()[0].startswith("zigbee/ezsp|znp  unbound")
    assert not runner.is_running
    await session.resolve()  # nothing new: still waiting


async def test_needs_without_a_runtime_list_what_was_given():
    controller = _ZigbeeController(build_test_platform())
    controller.peripherals = Peripherals({"zigbee": Endpoint("zigbee", "ezsp", "/dev/ttyUSB0")})
    session = _CliSession(controller)
    assert session.needs()[0] == "zigbee/ezsp|znp  -> /dev/ttyUSB0  by you"
    with pytest.raises(RuntimeError, match="by hand"):
        await session.resolve()


async def test_fetch_of_an_unanswering_device_keeps_what_it_has(session_and_controller, monkeypatch):
    session, controller = session_and_controller
    discovery = _discovery()
    controller.discoveries[discovery.id] = discovery
    device_id = await session.pair(discovery.id)

    async def unanswering(device: Device) -> None:
        return None

    monkeypatch.setattr(controller, "fetch", unanswering)
    assert await session.fetch(device_id) is True
    state = await session.device_state(device_id)
    assert state is not None and len(state.parameters) == 1
