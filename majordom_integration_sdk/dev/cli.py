"""Interactive REPL for running one integration standalone — the ``majordom-integration-sdk[cli]`` extra.

Ported from the MajorDom Hub's operator CLI and scoped to a single controller: start it under the
runtime (its needs bound as under the Hub) with a local repository, then pair / control / inspect
devices, and see or pin what its needs are bound to, from a prompt. Where :func:`run_controller`
just *watches*, this lets you *drive* the integration by hand.

Needs the ``cli`` extra (typer-shell + rich)::

    pip install "majordom-integration-sdk[cli]"

    import asyncio
    from majordom_integration_sdk.dev import run_cli
    import majordom_matter  # your integration

    asyncio.run(run_cli(majordom_matter.peripherals, db_path="devices.db"))
"""

from __future__ import annotations

import asyncio
import builtins
import json
import logging
import shutil
import sys
from collections.abc import Mapping, Sequence
from dataclasses import replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any
from uuid import UUID, uuid4, uuid5

import rich
from typer_shell import make_typer_shell

from ..controller.output import ControllerOutput
from ..peripherals import Bound, Endpoint, Peripheral
from ..schemas.command import DeviceCommand
from ..schemas.credentials import CredentialsType, ProvidedCredentials
from ..schemas.event import DeviceParameterChange
from ..schemas.parameter import ParameterRole
from . import Integration, _runner, build_platform

if TYPE_CHECKING:
    from majordom_integration_sdk.controller.output import AnyController

    from ..repository.protocol import DeviceRepositoryProtocol
    from ..runtime import Pinned, Runtime
    from ..schemas.device import Device

logger = logging.getLogger("majordom_integration_sdk.dev")


# --- prompt-safe output ------------------------------------------------------------------------
# The catch with an interactive REPL: the shell is blocked reading a line in a worker thread, so
# anything printed from elsewhere (discoveries/events on the event loop, or a stray log line) lands
# *on the prompt line* and eats what the user is typing. Print above the prompt and restore the
# cursor instead. Ported from the Hub CLI's `println`; falls back to a plain print when stdout
# isn't a TTY (pipes, tests, logs to a file) where the escape codes would just be noise.


def _println(msg: object):
    console = rich.get_console()  # markup off: the prefixes ("[error]") are text, not tags
    if not sys.stdout.isatty():
        console.print(msg, markup=False)
        return
    builtins.print("\x1b[s\x1b[1A\x1b[999D\x1b[1S\x1b[L", end="", flush=True)  # save, up, home, scroll, insert-line
    console.print(msg, end="", markup=False)
    builtins.print("\x1b[u", end="", flush=True)  # restore cursor to the prompt


def _print(*values: object, sep: str = "  "):
    """Prompt-safe print: wrap to the terminal width and emit each line via :func:`_println`."""
    columns, _ = shutil.get_terminal_size((80, 20))
    for line in sep.join(str(v) for v in values).split("\n"):
        if not line:
            _println("")
        for i in range(0, len(line), columns or 80):
            _println(line[i : i + (columns or 80)])


class _CapturingHandler(logging.Handler):
    """Buffer every log record instead of emitting it, so chatty controllers / discovery /
    matter-server logs (and warnings, via ``logging.captureWarnings``) don't disrupt the
    interactive prompt. The whole buffer is dumped to stderr once on exit or crash — quiet TUI
    during the session, full logs for debugging after."""

    def __init__(self):
        super().__init__()
        self.records: list[logging.LogRecord] = []

    def emit(self, record: logging.LogRecord):
        self.records.append(record)

    def dump(self):
        if not self.records:
            return
        builtins.print("\n--- captured logs (CLI session) ---", file=sys.stderr, flush=True)
        for record in self.records:
            builtins.print(self.format(record), file=sys.stderr, flush=True)


_CLI_ROOM = uuid5(UUID(int=0), "cli")  # the dev runner has no rooms: every device it pairs is in this one


# --- controller-driving core (testable without the REPL) ---------------------------------------


class _CliSession:
    """The id-based logic behind the CLI commands. Kept separate from the typer-shell wiring so it
    can be exercised directly against a fake controller in tests. Mirrors the Hub relay's object
    resolution (``repo.get`` + ``get_parameter_state`` + ``model_validate`` into the controller's
    ``device_type`` / ``parameter_type``)."""

    def __init__(self, controller: AnyController, runtime: Runtime | None = None):
        self._controller = controller
        self._runtime = runtime

    @property
    def discoveries(self):
        return self._controller.discoveries

    async def pair(self, discovery_id: UUID, credentials_type: str = "none", credentials_value: str = ""):
        discovery = self._controller.discoveries.get(discovery_id)
        if not discovery:
            return None
        credentials = ProvidedCredentials(type=CredentialsType(credentials_type), value=credentials_value or None)
        draft = self._controller.device_state_type(
            id=uuid4(),  # the Hub's own, which the integration never sees in lookups
            physical_id=discovery.id,
            name=discovery.device_name,
            category=discovery.device_category,
            icon=discovery.device_icon,
            room_id=_CLI_ROOM,
            transport=discovery.transport,
            integration=self._controller.key,
            manufacturer=discovery.device_manufacturer,
            parameters=[],
        )
        device = await self._controller.pair_device(discovery, draft, credentials)
        async with self._controller.platform.device_repository(self._controller) as repo:
            await repo.save(device)
        # as the Hub does once it saved the device
        if device.available:
            await self._controller.output.controller_did_connect_device(
                self._controller, physical_id=device.physical_id
            )
        await self._fetch(self._controller.device_type.model_validate(device.model_dump()))
        return device.physical_id

    async def pair_window(self, seconds: int):
        await self._controller.start_pairing_window(seconds)

    async def stop_pair_window(self):
        await self._controller.stop_pairing_window()

    async def list_devices(self):
        async with self._controller.platform.device_repository(self._controller) as repo:
            return await repo.get_all()

    async def device_state(self, physical_id: UUID):
        async with self._controller.platform.device_repository(self._controller) as repo:
            return await repo.state(physical_id=physical_id)

    async def _device(self, physical_id: UUID):
        async with self._controller.platform.device_repository(self._controller) as repo:
            device = await repo.get(physical_id=physical_id)
        return self._controller.device_type.model_validate(device) if device else None

    async def identify(self, physical_id: UUID) -> bool:
        if not (device := await self._device(physical_id)):
            return False
        await self._controller.identify(device)
        return True

    async def fetch(self, physical_id: UUID) -> bool:
        if not (device := await self._device(physical_id)):
            return False
        await self._fetch(device)
        return True

    async def _fetch(self, device: Device):
        """Fetches the device and saves what it read, as the Hub does; keeps what it has when it doesn't answer."""
        state = await self._controller.fetch(device)
        if state is None:
            return
        async with self._controller.platform.device_repository(self._controller) as repo:
            await repo.save(state)

    async def unpair(self, physical_id: UUID) -> bool:
        if not (device := await self._device(physical_id)):
            return False
        await self._controller.unpair(device)
        return True

    async def control(self, physical_id: UUID, parameter_id: UUID, value: object) -> str:
        async with self._controller.platform.device_repository(self._controller) as repo:
            device = await repo.get(physical_id=physical_id)
            if not device:
                return f"No device {physical_id}"
            command = DeviceCommand(device_id=device.id, parameter_id=parameter_id, value=value)
            parameter = await repo.get_parameter_state(physical_id=physical_id, parameter_id=parameter_id)
            if not parameter:
                return f"No parameter {parameter_id} on device {physical_id}"
            if parameter.role != ParameterRole.control:
                return f"Parameter {parameter_id} is not controllable (role={parameter.role.value})"
            await self._controller.send_command(
                command,
                self._controller.device_type.model_validate(device),
                self._controller.parameter_type.model_validate(parameter),
            )
        return "Command sent"

    # needs

    def needs(self) -> list[str]:
        """Each need: what it is bound to and who provides it, or why it isn't bound."""
        controller, runtime, rows = self._controller, self._runtime, []
        bound = runtime.bound(controller) if runtime else controller.peripherals.bound
        providers = runtime.providers(controller) if runtime else {}
        unbound = runtime.unbound(controller) if runtime else {}
        for need in controller.needs:
            wanted = f"{need.family}/{'|'.join(need.dialects) or '*'}{' (many)' if need.is_many else ''}"
            wanted += "" if need.is_required else " (optional)"
            if (endpoints := bound.get(need.family)) is not None:
                urls = ", ".join(
                    e.url or e.dialect for e in ([endpoints] if isinstance(endpoints, Endpoint) else endpoints)
                )
                by = providers.get(need.family, "you")
                rows.append(f"{wanted}  -> {urls}  by {', '.join(by) if isinstance(by, list) else by}")
            else:
                rows.append(f"{wanted}  unbound: {unbound.get(need.family, 'not given')}")
        return rows

    async def pin(self, family: str, url: str, dialect: str = ""):
        """Provide an endpoint yourself, e.g. ``zigbee socket://192.168.1.5:6638 ezsp``."""
        dialect = dialect or next(
            (n.dialects[0] for n in self._controller.needs if n.family == family and n.dialects), ""
        )
        await self._pinned().pin(Endpoint(family, dialect, url, is_shared=True))

    async def unpin(self, family: str):
        await self._pinned().unpin(family)

    async def resolve(self):
        await self._require_runtime().refresh()

    def _require_runtime(self) -> Runtime:
        if self._runtime is None:
            raise RuntimeError("No runtime here: the peripherals were given by hand")
        return self._runtime

    def _pinned(self) -> Pinned:
        from ..runtime import Pinned

        return next(p for p in self._require_runtime().peripherals if isinstance(p, Pinned))


class _CliControllerOutput(ControllerOutput):
    """The CLI's own output delegate — a different approach from the logging one: it shows each
    callback through the prompt-safe printer (intentional TUI content, not logs) *and* persists
    state to the repository, so ``devices`` / ``device`` reflect live availability and values. A
    single-controller stand-in for the Hub relay's output side."""

    async def controller_did_receive_discovery(self, controller, discovery):
        _print(f"[discovered] {discovery.id}  {discovery.device_name}  ({discovery.transport})")

    async def controller_did_update_discovery(self, controller, discovery):
        _print(f"[discovery updated] {discovery.id}")

    async def controller_did_lose_discovery(self, controller, discovery_id):
        _print(f"[discovery lost] {discovery_id}")

    async def controller_did_connect_device(self, controller, *, physical_id=None, device_id=None):
        _print(f"[connected] {physical_id or device_id}")
        async with controller.platform.device_repository(controller) as repo:
            if device := await _device(repo, physical_id, device_id):
                device.last_seen = datetime.now()
                device.available = True
                await repo.save(device)

    async def controller_did_lose_device(self, controller, *, physical_id=None, device_id=None):
        _print(f"[lost] {physical_id or device_id}")
        async with controller.platform.device_repository(controller) as repo:
            if device := await _device(repo, physical_id, device_id):
                device.available = False
                device.last_error = f"Device is no longer connected to the {controller.name} network"
                await repo.save(device)

    async def peripheral_did_receive_command(self, peripheral, action, author):
        _print(f"[command] {type(action).__name__} by {author!r}: {action!r}")

    async def peripheral_did_receive_events(self, peripheral, events):
        events = list(events)
        async with peripheral.platform.device_repository(peripheral) as repo:
            for event in events:
                if not isinstance(event, DeviceParameterChange):
                    continue
                if device := await repo.get(physical_id=event.physical_id):
                    device.last_seen = datetime.now()
                    await repo.save(device)
                if state := await repo.get_parameter_state(
                    physical_id=event.physical_id, parameter_id=event.parameter_id
                ):
                    state.value = event.value
                    await repo.save_parameter_state(physical_id=event.physical_id, parameter_state=state)
        for event in events:
            _print(f"[event] {type(event).__name__}: {event!r}")

    async def controller_did_encounter_error(self, controller, error):
        _print(f"[error] {error.id}: {error.message}")

    async def controller_did_resolve_error(self, controller, error_id):
        _print(f"[error resolved] {error_id}")

    async def controller_did_emit_notification(self, controller, notification):
        _print(f"[notification] {notification.type.value}/{notification.priority.value}: {notification.message}")


# --- the REPL ----------------------------------------------------------------------------------


async def _device(repo: DeviceRepositoryProtocol, physical_id: UUID | None, device_id: UUID | None) -> Device | None:
    if physical_id:
        return await repo.get(physical_id=physical_id)
    return next((device for device in await repo.get_all() if device.id == device_id), None)


async def run_cli(
    integration: Integration,
    *,
    storage_root: Path | None = None,
    db_path: str | Path | None = None,
    peripherals: Mapping[str, Bound] | None = None,
    runtime_peripherals: Sequence[Peripheral] | None = None,
    pinned: Sequence[Endpoint] = (),
    **platform: Any,
):
    """Start what ``integration`` exports (its ``peripherals``: the controller and the servers it needs) under the
    runtime, or only its controller with the ``peripherals`` you bind, with a local repository and drop into an
    interactive prompt. ``platform`` overrides fields of `Platform` (``region``); ``runtime_peripherals`` and
    ``pinned`` go to the runtime (`build_runtime`).
    ``db_path`` file-backs the repository so paired devices survive restarts; omit it for in-memory. ``exit`` / Ctrl-D
    leaves the prompt and stops everything cleanly."""
    # Capture all logs + warnings into a buffer for the duration of the session so they don't break
    # the interactive TUI; the buffer is dumped to stderr on exit/crash (see the finally block).
    # The CLI's own discovery/event/command output (via _print) stays visible and prompt-safe.
    root = logging.getLogger()
    saved_handlers, saved_level = root.handlers[:], root.level
    captured = _CapturingHandler()
    captured.setFormatter(logging.Formatter("%(asctime)s %(name)s %(levelname)s %(message)s"))
    root.handlers[:] = [captured]
    root.setLevel(logging.DEBUG)
    logging.captureWarnings(True)

    loop = asyncio.get_running_loop()

    base = replace(build_platform(storage_root=storage_root, db_path=db_path), **platform)
    # The output also persists state.
    runner = _runner(integration(base), storage_root, peripherals, runtime_peripherals, pinned, _CliControllerOutput())
    controller = runner.controller
    session = _CliSession(controller, runner.runtime)

    await runner.start()
    state = "started" if runner.is_running else "waiting for its needs (see `needs`)"
    _print(f"{controller.name} {state}. Type 'help' for commands, 'exit' to quit.")

    # Shell commands run in a worker thread (typer-shell blocks); hop back onto this loop to call
    # the controller's async API.
    def call(coro):
        return asyncio.run_coroutine_threadsafe(coro, loop).result()

    app = make_typer_shell(
        prompt=f"{controller.name.lower()} > ",
        intro=f"MajorDom {controller.name} standalone CLI. Type 'help' for commands, 'exit' to quit.",
    )

    @app.command()
    def discoveries():
        """List discoveries currently visible (id, name, transport, expected credentials)."""
        found = session.discoveries
        if not found:
            _print("(no discoveries yet)")
        for id, d in found.items():
            expects = ", ".join(o.type.value for o in d.expected_credentials_options)
            _print(f"{id}  {d.device_name}  transport={d.transport}  expects=[{expects}]")

    @app.command()
    def discovery(discovery_id: str):
        """Show full discovery info by id."""
        d = session.discoveries.get(UUID(discovery_id))
        _print(d.model_dump_json(indent=2) if d else f"No discovery {discovery_id}")

    @app.command()
    def pair(discovery_id: str, credentials_type: str = "none", credentials_value: str = ""):
        """Pair a discovered device. credentials_type must be one of the discovery's expected options
        (see `discovery`); credentials_value is the code/QR string when that type needs one."""
        device_id = call(session.pair(UUID(discovery_id), credentials_type, credentials_value))
        _print(f"Paired device {device_id}" if device_id else f"No discovery {discovery_id}")

    @app.command()
    def pair_window(seconds: int = 60):
        """Open a pairing/join window for `seconds` (Zigbee needs this; a no-op for integrations
        that discover continuously)."""
        call(session.pair_window(seconds))
        _print(f"Pairing window open for {seconds}s")

    @app.command()
    def stop_pair_window():
        """Close the pairing/join window early (a no-op for integrations that can't)."""
        call(session.stop_pair_window())
        _print("Pairing window closed")

    @app.command()
    def devices():
        """List paired devices (physical id, name, available)."""
        found = call(session.list_devices())
        if not found:
            _print("(no paired devices)")
        for device in found:
            _print(f"{device.physical_id}  {device.name}  available={device.available}")

    @app.command()
    def device(device_id: str):
        """List a paired device's parameters (id, name, role, visibility, value)."""
        state = call(session.device_state(UUID(device_id)))
        if not state:
            _print(f"No device {device_id}")
            return
        for p in state.parameters:
            _print(f"{p.id}  {p.name}  role={p.role.value}  visibility={p.visibility.value}  value={p.value!r}")

    @app.command()
    def identify(device_id: str):
        """Ask a device to identify itself (blink/beep)."""
        _print("identify sent" if call(session.identify(UUID(device_id))) else f"No device {device_id}")

    @app.command()
    def fetch(device_id: str):
        """Refresh a device's state from the device."""
        _print("fetched" if call(session.fetch(UUID(device_id))) else f"No device {device_id}")

    @app.command()
    def unpair(device_id: str):
        """Remove a paired device."""
        _print(f"Unpaired {device_id}" if call(session.unpair(UUID(device_id))) else f"No device {device_id}")

    @app.command()
    def control(device_id: str, parameter_id: str, value: str):
        """Send a command: device_id parameter_id value (value is parsed as JSON when possible, else
        used as a raw string). The target parameter must have the `control` role."""
        try:
            parsed: object = json.loads(value)
        except json.JSONDecodeError:
            parsed = value
        _print(call(session.control(UUID(device_id), UUID(parameter_id), parsed)))

    @app.command()
    def needs():
        """List the integration's needs: what each is bound to and by whom, or why it isn't bound."""
        for row in session.needs():
            _print(row)

    @app.command()
    def pin(family: str, url: str, dialect: str = ""):
        """Provide an endpoint for a need yourself, e.g. `pin zigbee socket://192.168.1.5:6638 ezsp` or
        `pin matter ws://127.0.0.1:5580` (dialect defaults to the need's first)."""
        call(session.pin(family, url, dialect))
        _print("\n".join(session.needs()))

    @app.command()
    def unpin(family: str):
        """Drop an endpoint you pinned: the runtime binds the need again."""
        call(session.unpin(family))
        _print("\n".join(session.needs()))

    @app.command()
    def resolve():
        """Look for radios again and bind every need anew."""
        call(session.resolve())
        _print("\n".join(session.needs()))

    # typer-shell parses sys.argv on start; clear it so a bare `run_cli()` doesn't inherit flags.
    sys.argv = sys.argv[:1]
    try:
        await loop.run_in_executor(None, app)
    except (KeyboardInterrupt, asyncio.CancelledError):
        pass
    finally:
        await runner.stop()
        _print(f"{controller.name} stopped.")
        # restore logging and dump everything captured during the session for debugging
        logging.captureWarnings(False)
        root.handlers[:], root.level = saved_handlers, saved_level
        captured.dump()


__all__ = ["run_cli"]
