"""Containers as peripherals: what they render, the ports they get, when they are ready, what they learn."""

import asyncio
import json
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel
from support import changed, run, settle, state, until

from majordom_integration_sdk import Endpoint, Need, Platform, Service
from majordom_integration_sdk.runtime import PeripheralState, PeripheralStatus
from majordom_integration_sdk.runtime import StatusKind as K
from majordom_integration_sdk.runtime.peripherals.hardware.catalog import Catalog
from majordom_integration_sdk.runtime.peripherals.hardware.drivers import Silabs
from majordom_integration_sdk.runtime.peripherals.services import builtin
from majordom_integration_sdk.runtime.peripherals.services.compose import Compose, _Host
from majordom_integration_sdk.testing import FakeCompose, FakePeripheral, RecordingRuntimeOutput, build_test_platform

IP = Endpoint("ip", is_shared=True)
MULTIPAN = Endpoint("multipan", "silabs-cpc", "/dev/ttyUSB0", params={"baud": 460800, "flow_control": True})
NCP = Endpoint("zigbee", "ezsp", "/dev/ttyUSB1", params={"baud": 115200, "flow_control": True})
RCP = Endpoint("thread", "spinel", "/dev/ttyUSB2", params={"baud": 460800, "flow_control": True})


@pytest.fixture(autouse=True)
def listening(monkeypatch) -> set[int]:
    """Host ports something listens on; none unless a test says so."""
    ports: set[int] = set()
    monkeypatch.setattr(
        "majordom_integration_sdk.runtime.peripherals.services.compose._is_listening", ports.__contains__
    )
    return ports


@pytest.fixture(autouse=True)
def no_thread_network(monkeypatch):
    """The built-in border routers form and read no real network."""

    async def nothing(*args: Any):
        return None

    for talking in ("join_network", "active_dataset", "network_channel", "move_channel"):
        monkeypatch.setattr(builtin, talking, nothing)


def host() -> FakePeripheral:
    return FakePeripheral("host", provides=[IP])


def stick(name: str, *provides: Endpoint) -> FakePeripheral:
    return FakePeripheral(name, provides=provides)


def zigbee() -> FakePeripheral:
    return FakePeripheral("zigbee", [Need("zigbee")])


def matter(**compose: Any) -> tuple[FakePeripheral, Service]:
    server = Service(
        "matterjs-server",
        compose={"image": "matter", "environment": {"OTBR": "{peripherals.thread.url}"} | compose},
        needs=[Need("ip"), Need("thread", ["otbr-rest"], is_required=False)],
        provides=[Endpoint("matter", "matter-server-ws", "ws://127.0.0.1:{ports.api}/ws")],
        ports={"api": 5580},
    )
    return FakePeripheral("matter", [Need("matter", ["matter-server-ws"])]), server


def compose(tmp_path) -> dict[str, Any]:
    return json.loads((tmp_path / "data" / "peripherals" / "compose" / "compose.json").read_text())["services"]


async def test_a_multipan_stick_serves_zigbee_and_matter_through_one_container(tmp_path):
    radio, integration, (app, server), otbr = stick("sky", MULTIPAN), zigbee(), matter(), builtin.otbr()
    peripherals = (host(), radio, builtin.silabs_multiprotocol(), otbr, integration, server, app)
    runtime = await run(tmp_path, FakeCompose(), *peripherals)

    # it shares the radio's one channel with Thread: Zigbee follows an imported Thread network's
    zigbee_link = Endpoint(
        "zigbee", "ezsp", "socket://127.0.0.1:9999", params={"multipan": True, "control": "127.0.0.1:9998"}
    )
    assert integration.peripherals.endpoint("zigbee") == zigbee_link
    assert app.peripherals.endpoint("matter").url == "ws://127.0.0.1:5580/ws"
    services = compose(tmp_path)
    assert set(services) == {"silabs-multiprotocol", "matterjs-server"}  # no one binds the standalone border router
    assert services["silabs-multiprotocol"]["devices"][0] == "/dev/ttyUSB0:/dev/ttyRCP"
    environment = services["silabs-multiprotocol"]["environment"]
    assert (environment["RADIO_DEVICE"], environment["RADIO_BAUD"], environment["RADIO_HARDFLOW"]) == (
        "/dev/ttyRCP",
        "460800",
        "true",
    )
    assert services["matterjs-server"]["environment"]["OTBR"] == "http://127.0.0.1:8081"
    assert "depends_on" not in services["matterjs-server"]  # its border router coming and going doesn't restart it
    assert runtime.users(radio) == ["silabs-multiprotocol", "zigbee", "matterjs-server", "matter"]
    assert runtime.uses(app) == ["matterjs-server", "host", "silabs-multiprotocol", "compose", "sky"]
    assert runtime.reach([MULTIPAN]) == ["thread", "zigbee"]  # through the containers it would run
    assert runtime.status(otbr) == PeripheralStatus(
        PeripheralState.WAITING, K.NEEDS_UNBOUND, "need thread/spinel: nothing offers it"
    )


async def test_a_board_uart_without_flow_control_renders_its_own_serial_settings(tmp_path):
    wired = Silabs().serves("multipan-rcp", "/dev/ttyAMA3", {"baud": 115200, "flow_control": False})  # the CM4's MG26
    await run(tmp_path, FakeCompose(), host(), stick("board", *wired), builtin.silabs_multiprotocol(), zigbee())
    service = compose(tmp_path)["silabs-multiprotocol"]
    assert service["devices"][0] == "/dev/ttyAMA3:/dev/ttyRCP"
    assert (service["environment"]["RADIO_BAUD"], service["environment"]["RADIO_HARDFLOW"]) == ("115200", "false")
    assert "RADIO_RESET_GPIO" not in service["environment"]  # no reset line wired: left unset


async def test_a_board_uart_with_a_reset_line_has_the_radio_pulsed_through_it(tmp_path):
    params = {"baud": 115200, "flow_control": False, "reset_gpio": "gpiochip0:23"}  # the CM4's MG26 RESETn
    wired = Silabs().serves("multipan-rcp", "/dev/ttyAMA3", params)
    await run(tmp_path, FakeCompose(), host(), stick("board", *wired), builtin.silabs_multiprotocol(), zigbee())
    service = compose(tmp_path)["silabs-multiprotocol"]
    assert service["environment"]["RADIO_RESET_GPIO"] == "gpiochip0:23"
    assert service["privileged"]  # it sees the host's /dev/gpiochip0 without a device mapping


async def test_a_border_router_runs_the_image_the_firmware_channel_lists(tmp_path):
    channels = Catalog.default().channels
    images = [
        {"name": f"ghcr.io/majordom-systems/{name}", "tag": "t", "digest": f"sha256:{name}", "platforms": []}
        for name in ("multiprotocol", "otbr")
    ]
    catalog = Catalog({**channels, "stable": {**channels["stable"], "images": images}})
    peripherals = host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol(), zigbee()
    await run(tmp_path, FakeCompose(catalog=catalog), *peripherals)
    image = compose(tmp_path)["silabs-multiprotocol"]["image"]
    assert image == "ghcr.io/majordom-systems/multiprotocol@sha256:multiprotocol"


@pytest.mark.parametrize("has_avahi", [True, False])
async def test_the_multipan_border_router_publishes_through_the_hosts_avahi_when_it_runs(
    tmp_path, monkeypatch, has_avahi
):
    monkeypatch.setattr(_Host, "avahi", has_avahi)
    await run(tmp_path, FakeCompose(), host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol(), zigbee())
    volumes = compose(tmp_path)["silabs-multiprotocol"]["volumes"]
    assert ("/run/dbus:/run/dbus" in volumes) == has_avahi


async def test_learning_the_thread_network_recreates_no_border_router(tmp_path):
    containers = FakeCompose()
    network = Platform(documents_root=tmp_path / "data" / "peripherals", thread_dataset="0e08hub")
    peripherals = (host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol(), zigbee())
    runtime = await run(tmp_path, containers, *peripherals, platform=network)
    applied = len(containers.calls)

    await runtime.update_platform(replace(network, thread_dataset="0e08learned"))  # provisioned onto it instead
    await settle(runtime)
    assert containers.calls[applied:] == []


async def test_split_radios_use_direct_zigbee_and_a_standalone_border_router(tmp_path):
    ncp, rcp, integration, (app, server) = stick("ncp", NCP), stick("rcp", RCP), zigbee(), matter()
    peripherals = (host(), ncp, rcp, builtin.silabs_multiprotocol(), builtin.otbr(), integration, server, app)
    await run(tmp_path, FakeCompose(), *peripherals)

    assert integration.peripherals.endpoint("zigbee") == NCP
    assert set(compose(tmp_path)) == {"otbr", "matterjs-server"}
    assert compose(tmp_path)["otbr"]["devices"][0] == "/dev/ttyUSB2:/dev/ttyRCP"
    rcp_url = "spinel+hdlc+uart:///dev/ttyRCP?uart-baudrate=460800&uart-flow-control"
    assert compose(tmp_path)["otbr"]["environment"]["OT_RCP_DEVICE"] == rcp_url


@pytest.mark.parametrize(
    ("router", "radio", "listening"),
    [(builtin.silabs_multiprotocol, MULTIPAN, "LISTEN_ADDRESS"), (builtin.otbr, RCP, "OT_REST_LISTEN_ADDR")],
)
async def test_a_border_router_answers_only_the_hub_unless_the_host_listens_on_the_lan(
    tmp_path, router, radio, listening
):
    service, matter = router(), FakePeripheral("matter", [Need("thread", ["otbr-rest"])])
    await run(tmp_path, FakeCompose(), host(), stick("radio", radio), service, matter)
    assert compose(tmp_path)[service.name]["environment"][listening] == "127.0.0.1"  # over loopback, on the host

    served, service, matter = tmp_path / "served", router(), FakePeripheral("matter", [Need("thread", ["otbr-rest"])])
    containers = FakeCompose(listen_address="0.0.0.0")  # served to the LAN: no password guards it
    await run(served, containers, host(), stick("radio", radio), service, matter)
    assert compose(served)[service.name]["environment"][listening] == "0.0.0.0"
    assert "is_exposed_on_lan" not in service.Settings.model_fields  # the host's switch, not the user's


async def test_a_container_keeps_its_data_in_its_documents_folder(tmp_path):
    otbr, matter = builtin.otbr(), FakePeripheral("matter", [Need("thread", ["otbr-rest"])])
    await run(tmp_path, FakeCompose(), host(), stick("rcp", RCP), otbr, matter)
    assert compose(tmp_path)["otbr"]["volumes"][0] == f"{tmp_path}/data/peripherals/otbr:/data"
    assert (tmp_path / "data" / "peripherals" / "otbr").is_dir()


async def test_the_folders_a_container_binds_from_its_data_are_created_before_docker_would_as_root(tmp_path):
    # a factory reset then removes what the container wrote in them through Docker, and the folders as the hub's user
    await run(tmp_path, FakeCompose(), host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol(), zigbee())
    data = tmp_path / "data" / "peripherals" / "silabs-multiprotocol"
    assert sorted(path.name for path in data.iterdir()) == ["thread", "zigbee"]


async def test_a_wipe_empties_a_service_s_data_through_docker_in_its_own_image(tmp_path):
    # its container wrote there as root, which the hub's user can't remove (a factory reset): the Thread network
    containers, otbr, matter = FakeCompose(), builtin.otbr(), FakePeripheral("matter", [Need("thread", ["otbr-rest"])])
    runtime = await run(tmp_path, containers, host(), stick("rcp", RCP), otbr, matter)
    data = otbr.platform.documents_folder(otbr)
    (data / "0_a5c.data").write_text("dataset")
    with pytest.raises(RuntimeError, match="runs"):
        await containers.wipe(otbr)  # its container would write on

    await runtime.stop()
    applied = len(containers.calls)
    await containers.wipe(otbr)
    image = containers.catalog.image("ghcr.io/majordom-systems/otbr")
    assert containers.calls[applied:] == [
        ("run", "--rm", "--pull", "never", "--network", "none", "--userns", "host", "--user", "0", "--entrypoint")
        + ("find", "-v", f"{data}:/d", image, "/d", "-mindepth", "1", "-delete")
    ]

    (data / "0_a5c.data").unlink()
    await containers.wipe(otbr)
    assert len(containers.calls) == applied + 1  # nothing to remove: no container run


async def test_a_wipe_reaches_a_service_that_never_ran(tmp_path):
    # a factory reset wipes every container's data: one the hub never started has no settings to render with
    containers, otbr = FakeCompose(), builtin.otbr()
    otbr.platform = build_test_platform(tmp_path)
    data = otbr.platform.documents_folder(otbr)
    (data / "0_a5c.data").write_text("dataset")

    await containers.wipe(otbr)
    assert containers.calls[-1][-5:] == (
        containers.catalog.image("ghcr.io/majordom-systems/otbr"),
        "/d",
        "-mindepth",
        "1",
        "-delete",
    )


async def test_without_radios_zigbee_waits_and_matter_runs_over_ip(tmp_path):
    integration, (app, server) = zigbee(), matter()
    peripherals = (host(), builtin.silabs_multiprotocol(), builtin.otbr(), integration, server, app)
    runtime = await run(tmp_path, FakeCompose(), *peripherals)

    assert state(runtime, integration) == PeripheralState.WAITING
    assert state(runtime, app) == PeripheralState.RUNNING
    # unset, not set to nothing: a server parsing it (matterjs-server's BLUETOOTH_ADAPTER as an integer) would fail
    assert "OTBR" not in compose(tmp_path)["matterjs-server"]["environment"]


async def test_an_endpoint_given_first_replaces_the_border_router(tmp_path):
    mine = stick("pinned", Endpoint("thread", "otbr-rest", "http://mine:8081", is_shared=True))
    app, server = matter()
    await run(tmp_path, FakeCompose(), mine, host(), stick("rcp", RCP), builtin.otbr(), server, app)

    assert set(compose(tmp_path)) == {"matterjs-server"}
    assert compose(tmp_path)["matterjs-server"]["environment"]["OTBR"] == "http://mine:8081"


async def test_a_disabled_integration_takes_its_container_down(tmp_path):
    app, server = matter()
    runtime = await run(tmp_path, FakeCompose(), host(), server, app)
    assert set(compose(tmp_path)) == {"matterjs-server"}

    await runtime.disable(app)
    assert compose(tmp_path) == {}


class Keys(BaseModel):
    key: str = "secret"


async def test_a_service_setting_recreates_only_that_service(tmp_path):
    zwave_server = Service(
        "zwave-js-server",
        compose={"image": "zwave", "environment": {"KEY": "{settings.key}"}},
        needs=[Need("ip")],
        provides=[Endpoint("zwave", "zwave-js-ws", "ws://127.0.0.1:3000")],
        settings=Keys,
    )
    zwave = FakePeripheral("zwave", [Need("zwave")])
    app, server = matter()
    runtime = await run(tmp_path, FakeCompose(), host(), zwave_server, zwave, server, app)
    before = compose(tmp_path)
    assert before["zwave-js-server"]["environment"]["KEY"] == "secret"

    await runtime.update_settings(zwave_server, {"key": "other"})
    await settle(runtime)
    after = compose(tmp_path)
    assert {name for name in before if before[name] != after[name]} == {"zwave-js-server"}
    assert zwave.calls == ["start"]  # what it is bound to is the same: it reconnects on its own


async def test_the_rendered_containers_and_the_settings_are_kept_from_other_users(tmp_path):
    keys = Service(
        "zwave-js-server", {"environment": {"KEY": "{settings.key}"}}, provides=[Endpoint("zwave")], settings=Keys
    )
    await run(tmp_path, FakeCompose(), keys, FakePeripheral("zwave", [Need("zwave")]))  # its network keys
    assert compose(tmp_path)["zwave-js-server"]["environment"] == {"KEY": "secret"}
    for kept in (tmp_path / "data" / "peripherals" / "compose" / "compose.json", tmp_path / "data" / "state.json"):
        assert kept.stat().st_mode & 0o777 == 0o600


async def test_a_moved_need_recreates_a_service_only_when_it_renders_otherwise(tmp_path):
    containers, radio = FakeCompose(), stick("sky", NCP)
    bridge = Service("bridge", {"devices": ["{peripherals.zigbee.url}:/dev/ttyRCP"]}, [Need("zigbee")], [Endpoint("b")])
    runtime = await run(tmp_path, containers, radio, bridge, FakePeripheral("user", [Need("b")]))
    applied = len(containers.calls)

    radio.provided = [replace(NCP, params={"baud": 57600})]  # moved, but what it renders is the same
    await changed(runtime, radio)
    assert containers.calls[applied:] == [] and state(runtime, bridge) == PeripheralState.RUNNING

    radio.provided = [replace(NCP, url="/dev/ttyUSB9")]
    await changed(runtime, radio)
    assert compose(tmp_path)["bridge"]["devices"] == ["/dev/ttyUSB9:/dev/ttyRCP"]


async def test_the_platform_facts_render_and_a_change_recreates_only_what_renders_them(tmp_path):
    before, containers = Platform(documents_root=tmp_path / "data" / "peripherals", region="Europe"), FakeCompose()
    app, server = matter(REGION="{platform.region}")
    plain = Service("plain", {"image": "plain"}, [Need("ip")], [Endpoint("plain")])
    user = FakePeripheral("user", [Need("plain")], answer=True)
    runtime = await run(tmp_path, containers, host(), server, app, plain, user, platform=before)
    assert compose(tmp_path)["matterjs-server"]["environment"]["REGION"] == "Europe"
    applied = len(containers.calls)

    await runtime.update_platform(replace(before, region="USA"))
    await settle(runtime)
    assert compose(tmp_path)["matterjs-server"]["environment"]["REGION"] == "USA"
    assert len([call for call in containers.calls[applied:] if "-f" in call]) == 2  # without it, then with it again
    assert runtime.status(server).state == PeripheralState.RUNNING
    assert app.changes == user.changes == [("platform", before)]  # the integrations hear it too


async def test_a_service_renders_only_when_it_is_created(tmp_path):
    class InPlace(Service):
        async def platform_facts_did_change(self, before: Platform) -> bool:
            return True  # it takes the region over its API

    europe = Platform(documents_root=tmp_path / "data" / "peripherals", region="Europe")
    radio = InPlace(
        "radio", {"image": "radio", "environment": {"REGION": "{platform.region}"}}, [Need("ip")], [Endpoint("r")]
    )
    plain = Service("plain", {"image": "plain"}, [Need("ip")], [Endpoint("plain")])
    user = FakePeripheral("user", [Need("r"), Need("plain")])
    runtime = await run(tmp_path, FakeCompose(), host(), radio, plain, user, platform=europe)

    await runtime.update_platform(replace(europe, region="USA"))
    await runtime.restart(plain)
    await settle(runtime)
    assert compose(tmp_path)["radio"]["environment"]["REGION"] == "Europe"  # not recreated behind its back


async def test_a_container_still_starting_is_recreated_once_it_serves_only_if_the_facts_render_it(tmp_path):
    gate, containers, created = asyncio.Event(), FakeCompose(), set()
    europe = Platform(documents_root=tmp_path / "data" / "peripherals", region="Europe")

    class Slow(Service):
        async def is_healthy(self) -> bool:
            created.add(self.name)
            await gate.wait()
            return True

    environment = {"REGION": "{platform.region}"}
    renders = Slow("renders", {"image": "r", "environment": environment}, [Need("ip")], [Endpoint("r")])
    plain = Slow("plain", {"image": "plain"}, [Need("ip")], [Endpoint("plain")])
    user = FakePeripheral("user", [Need("r"), Need("plain")])
    runtime = await run(tmp_path, containers, host(), renders, plain, user, settled=False, platform=europe)
    await until(runtime, lambda: created == {"renders", "plain"}, settled=False)
    applied = len(containers.calls)

    await runtime.update_platform(replace(europe, region="USA"))
    gate.set()
    await settle(runtime)
    assert compose(tmp_path)["renders"]["environment"]["REGION"] == "USA"
    assert len([call for call in containers.calls[applied:] if "-f" in call]) == 2  # renders' only: down, then up
    assert state(runtime, user) == PeripheralState.RUNNING


async def test_services_get_free_host_ports_and_keep_them(tmp_path, listening):
    async def ezsp() -> tuple[str, str]:
        """The zigbee URL bound after a (re)boot, and the port the container got."""
        integration = zigbee()
        peripherals = (host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol(), integration)
        runtime = await run(tmp_path, FakeCompose(), *peripherals)
        port = compose(tmp_path)["silabs-multiprotocol"]["environment"]["EZSP_TCP_PORT"]
        await runtime.stop()
        return integration.peripherals.endpoint("zigbee").url, port

    assert await ezsp() == ("socket://127.0.0.1:9999", "9999")  # the preferred port, free

    listening.add(9999)  # after a reboot something else took it before our container came up
    moved, port = await ezsp()
    assert moved == f"socket://127.0.0.1:{port}" != "socket://127.0.0.1:9999"

    listening.clear()  # the preferred port is free again: the service stays where it is now
    assert (await ezsp())[0] == moved


async def test_a_port_held_by_our_own_running_container_is_kept(tmp_path, listening, monkeypatch):
    peripherals = (host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol())
    runtime = await run(tmp_path, FakeCompose(), *peripherals, zigbee())
    await runtime.stop()
    listening.update({9999, 8081})  # our silabs-multiprotocol container is up and holds them

    async def containers(self) -> set[str]:
        return {"silabs-multiprotocol"}

    monkeypatch.setattr(Compose, "_containers", containers)
    integration = zigbee()
    await run(tmp_path, FakeCompose(), *peripherals, integration)
    assert integration.peripherals.endpoint("zigbee").url == "socket://127.0.0.1:9999"


async def test_services_preferring_the_same_port_get_different_ones(tmp_path):
    bridge = Service(
        "bridge",
        {"image": "bridge", "command": ["--port", "{ports.api}"]},
        provides=[Endpoint("bridge", "x", "ws://127.0.0.1:{ports.api}")],
        ports={"api": 5580},
    )
    user = FakePeripheral("user", [Need("bridge")])
    app, server = matter()
    await run(tmp_path, FakeCompose(), host(), server, app, bridge, user)
    api = compose(tmp_path)["bridge"]["command"][1]
    assert user.peripherals.endpoint("bridge").url == f"ws://127.0.0.1:{api}"
    ports = {api, app.peripherals.endpoint("matter").url.rsplit(":", 1)[1].removesuffix("/ws")}
    assert len(ports) == 2 and "5580" in ports  # one got the port both prefer, the other another


class Router(Service):
    """A border router that is set up once it answers and knows its Thread network."""

    def __init__(self):
        super().__init__("router", {"image": "router"}, [Need("ip")], [Endpoint("thread", "rest", "http://ours")])
        self.release, self.calls = asyncio.Event(), []

    async def provision(self, endpoint: Endpoint):
        await self.release.wait()
        self.calls.append(("provision", endpoint.url))

    async def start(self):
        await super().start()
        self.calls.append(("learn", "http://ours"))
        await self.output.peripheral_did_learn(self, {"thread_dataset": "0e08"})


async def test_what_needs_a_service_waits_for_its_setup_then_hears_what_it_learned(tmp_path):
    router, output = Router(), RecordingRuntimeOutput()
    thread = FakePeripheral("thread", [Need("thread")])
    runtime = await run(tmp_path, FakeCompose(), host(), router, thread, output=output, settled=False)
    await until(runtime, lambda: state(runtime, router) == PeripheralState.STARTING, settled=False)
    assert runtime.status(thread) == PeripheralStatus(PeripheralState.WAITING, K.NEEDS_STARTING, "waiting for router")

    await runtime.refresh()  # something else changed meanwhile: its setup goes on
    router.release.set()
    await until(runtime, lambda: state(runtime, thread) == PeripheralState.RUNNING)
    assert router.calls == [("provision", "http://ours"), ("learn", "http://ours")]
    assert output.learned == [("router", {"thread_dataset": "0e08"})]

    await runtime.restart(router)  # recreated: it may hold another network now
    await until(runtime, lambda: len(output.learned) == 2)
    assert router.calls[-2:] == [("provision", "http://ours"), ("learn", "http://ours")]
    assert thread.calls == ["start"]


class Docker:
    """Docker, faked: ``calls`` it got; a container runs once applied, and its ports answer while ``is_answering``.
    Applying fails while ``failure`` is set; it isn't reachable unless ``is_reachable``, can't tell what runs unless
    ``is_listing``."""

    def __init__(self):
        self.calls: list[tuple[str, ...]] = []
        self.applied: list[set[str]] = []  # the services of each compose file it took
        self.composes: list[Compose] = []
        self.is_answering = self.is_reachable = self.is_listing = True
        self.left_running: set[str] = set()  # containers that outlived the runtime that ran them
        self.failure = b""
        self.gate: asyncio.Event | None = None  # while set, applying waits for it

    async def exec(self, *args: str, **kwargs: Any) -> "Process":
        self.calls.append(args)
        if "info" in args:
            return Process(b"", 0 if self.is_reachable else 1)
        if "ps" in args:
            running = "\n".join({*self.left_running, *(name for c in self.composes for name in c._running)})
            return Process(running.encode(), 0 if self.is_listing else 1)
        self.applied.append(set(json.loads(Path(args[args.index("-f") + 1]).read_text())["services"]))
        return Process(self.failure, 1 if self.failure else 0, self.gate)

    def holds(self, port: int) -> bool:
        running = (
            ports for compose in self.composes for name, ports in compose.ports.items() if name in compose._running
        )
        return self.is_answering and any(port in ports.values() for ports in running)


class Process:
    def __init__(self, output: bytes, returncode: int, gate: asyncio.Event | None = None):
        self.output, self.returncode, self.gate = output, returncode, gate

    async def communicate(self) -> tuple[bytes, bytes]:
        if self.gate:
            await self.gate.wait()
        return self.output, b""


@pytest.fixture
def docker(monkeypatch, listening) -> Docker:
    docker, init = Docker(), Compose.__init__

    def record(self):
        init(self)
        docker.composes.append(self)

    monkeypatch.setattr(Compose, "__init__", record)
    monkeypatch.setattr("asyncio.create_subprocess_exec", docker.exec)
    monkeypatch.setattr(
        "majordom_integration_sdk.runtime.peripherals.services.compose._is_listening",
        lambda port: port in listening or docker.holds(port),
    )
    return docker


async def test_without_docker_the_services_wait_saying_so(tmp_path, docker):
    docker.is_reachable = False
    app, server = matter()
    containers = Compose()
    runtime = await run(tmp_path, containers, host(), server, app)
    await until(runtime, lambda: state(runtime, containers) == PeripheralState.FAILED)
    assert runtime.status(containers).detail.startswith("Docker isn't reachable: docker info")
    reason = "need matter/matter-server-ws: matterjs-server can't run (need container/compose: compose is failed)"
    assert runtime.status(app) == PeripheralStatus(PeripheralState.WAITING, K.NEEDS_UNBOUND, reason)


async def test_a_port_stays_while_docker_cant_tell_what_runs(tmp_path, docker, listening):
    app, server = matter()
    runtime = await run(tmp_path, Compose(), host(), server, app)
    await runtime.stop()
    listening.add(5580)  # our container is still up after the hub restarted: it holds its port
    docker.left_running.add("matterjs-server")
    docker.is_listing = False

    app, server = matter()
    runtime = await run(tmp_path, Compose(), host(), server, app)
    assert state(runtime, app) == PeripheralState.WAITING
    docker.is_listing = True
    await until(runtime, lambda: state(runtime, app) == PeripheralState.RUNNING)
    assert app.peripherals.endpoint("matter").url == "ws://127.0.0.1:5580/ws"


async def test_the_last_container_goes_with_the_runtime(tmp_path, docker):
    # `compose down` takes only what the file names, and with nothing left to run the file names none
    app, server = matter()
    runtime = await run(tmp_path, Compose(), host(), server, app)
    await runtime.stop()
    assert [call[-2:] for call in docker.calls if "-f" in call][-1] == ("down", "--remove-orphans")


async def test_a_failed_compose_up_is_tried_again(tmp_path, docker):
    docker.failure = b"Conflict. The container name is already in use"
    app, server = matter()
    runtime = await run(tmp_path, Compose(), host(), server, app)
    assert runtime.status(server).state == PeripheralState.WAITING
    assert "Conflict. The container name is already in use" in runtime.status(server).detail

    docker.failure = b""
    await until(runtime, lambda: state(runtime, app) == PeripheralState.RUNNING)
    assert [call[-3:] for call in docker.calls if "-f" in call] == [("up", "-d", "--remove-orphans")] * 2


async def test_a_container_is_ready_once_compose_runs_it_and_its_ports_answer(tmp_path, docker):
    docker.is_answering = False
    app, server = matter()
    runtime = await run(tmp_path, Compose(), host(), server, app, settled=False)
    await until(runtime, lambda: state(runtime, server) == PeripheralState.STARTING, settled=False)
    assert runtime.status(app).detail == "waiting for matterjs-server"

    docker.is_answering = True
    await until(runtime, lambda: state(runtime, app) == PeripheralState.RUNNING)


async def test_a_container_that_never_answers_fails_its_start(tmp_path, docker):
    docker.is_answering = False
    app, server = matter()
    server.start_timeout = 0.05
    runtime = await run(tmp_path, Compose(), host(), server, app)
    await until(runtime, lambda: state(runtime, server) == PeripheralState.FAILED)
    assert runtime.status(server) == PeripheralStatus(PeripheralState.FAILED, K.GAVE_UP, "didn't start within 0.05 s")
    assert runtime.status(app).detail == "need matter/matter-server-ws: matterjs-server is failed"


async def test_restarting_a_service_recreates_only_its_container(tmp_path, docker):
    app, server = matter()
    integration = zigbee()
    peripherals = (host(), stick("sky", MULTIPAN), builtin.silabs_multiprotocol(), integration, server, app)
    runtime = await run(tmp_path, Compose(), *peripherals)
    await until(runtime, lambda: state(runtime, app) == state(runtime, integration) == PeripheralState.RUNNING)
    before = compose(tmp_path)

    await runtime.restart(server)
    await until(runtime, lambda: state(runtime, server) == PeripheralState.RUNNING)
    assert compose(tmp_path) == before
    assert [call[-1] for call in docker.calls if "-f" in call][-2:] == ["--remove-orphans"] * 2  # without, with it
    assert (app.calls, integration.calls) == (["start"], ["start"])


async def test_a_container_whose_start_was_stopped_is_taken_down(tmp_path, docker):
    app, server = matter()
    plain = Service("plain", {"image": "plain"}, [Need("ip")], [Endpoint("plain")])
    user = FakePeripheral("user", [Need("plain")])
    runtime = await run(tmp_path, Compose(), host(), server, app)
    await until(runtime, lambda: state(runtime, app) == PeripheralState.RUNNING)

    docker.gate = asyncio.Event()
    runtime.given += [plain, user]
    refresh = asyncio.ensure_future(runtime.refresh())
    await until(runtime, lambda: docker.applied[-1] == {"matterjs-server", "plain"}, settled=False)
    asyncio.get_running_loop().call_later(0.05, docker.gate.set)  # docker takes it after all
    await runtime.disable(user)
    await refresh
    await settle(runtime)
    assert docker.applied[-1] == {"matterjs-server"}
