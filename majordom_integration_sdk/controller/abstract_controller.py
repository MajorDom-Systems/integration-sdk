"""
Entrypoint and lifecycle boundary for an integration's Controller.
See docs.majordom.io/device-integration for the full integration guide.
"""

from __future__ import annotations

import re
from abc import ABC, abstractmethod
from collections.abc import Collection, Sequence
from typing import Any, cast, final
from uuid import UUID, uuid5

from pydantic import BaseModel
from slugify import slugify

from majordom_integration_sdk.controller.output import ControllerOutput, LoggingControllerOutput
from majordom_integration_sdk.imports import ImportMode, ImportOffer, ImportPart, ImportReport, ImportSource
from majordom_integration_sdk.peripherals import Need, Peripheral, PeripheralChange
from majordom_integration_sdk.platform import Platform
from majordom_integration_sdk.schemas.command import DeviceCommand
from majordom_integration_sdk.schemas.device import Device, DeviceState, Discovery, Parameter, ProvidedCredentials

_NAME_HELP = (
    "The integration name is auto-derived from your controller class name; set a class-level "
    '`name` only to override it (e.g. `name = "ZigBee"`). '
    "See the example integration at https://docs.majordom.io/device-integration"
)


def _titleize(class_name: str) -> str:
    """Human-readable integration name derived from a controller class name.

    Strips a trailing "Controller" and splits CamelCase/PascalCase into spaced words:
    ``HueController`` -> ``"Hue"``, ``ZigBeeController`` -> ``"Zig Bee"``. Set an explicit
    ``name`` on the subclass to override when you want different casing (e.g. ``"ZigBee"``).
    """
    base = class_name[: -len("Controller")] if class_name.endswith("Controller") else class_name
    words = re.findall(r"[A-Z]+(?=[A-Z][a-z])|[A-Z]?[a-z]+|[A-Z]+|\d+", base)
    return " ".join(words) or base


class AbstractController[
    TDevice: Device,
    TParameter: Parameter,
    TSettings: BaseModel = Any,
    TDeviceState: DeviceState = DeviceState,
](Peripheral[TSettings], ABC):
    """
    Base class for all integration controllers.
    Defines the interface the Hub uses to interact with an integration — its package's ``peripherals(platform)`` builds the subclass, the runtime starts and stops it, and the Hub drives it by calling these methods.

    A controller is a `Peripheral` like any other: the runtime starts it once its required needs are bound to what
    runs, stops it when one is lost, and hands moved needs, settings and platform facts over to its hooks. Its integration
    package exports it next to the servers it needs, which run while it does, given the platform the Hub builds for
    the integration::

        def peripherals(platform: Platform) -> list[Peripheral]:
            return [matterjs_server(), MatterController(platform)]

    It holds:

    - ``self.platform``: the host, the same for every peripheral, given to its constructor: its facts (``region``,
      ``wifi``, ``thread_dataset``), its device repository and a documents folder, scoped to the controller
      (``self.platform.device_repository(self)``, ``self.platform.documents_folder(self)``);
    - ``self.output``: what it reports (``controller_did_…``: discoveries, devices, events, errors, notifications,
      what it provides), which the runtime relays to the Hub; it logs them in library mode until you give yours;
    - ``self.settings``: its validated ``Settings``, declared as a nested ``class Settings(BaseModel)`` named as the
      third type parameter, ``AbstractController[Device, Parameter, "HueController.Settings"]``; `NoSettings` without;
    - its device-state model, the fourth type parameter (`DeviceState` by default), returned by ``device_state_type``:
      what ``pair_device`` is given as its draft and returns;
    - ``self.peripherals``: the endpoints its needs are bound to (``endpoint()``, ``endpoints()``, ``instance()``).

    In library mode, with no runtime, give it any settings, hand the bound needs over yourself and, to hear what it
    reports rather than read it in the log, your output::

        controller = HueController(platform, settings=HueController.Settings(bridge="192.168.1.2"))
        controller.peripherals = Peripherals({"mdns": Endpoint("mdns", "zeroconf", instance=zeroconf)})
        controller.output = MyOutput()  # a ControllerOutput
    """

    def __init_subclass__(cls, **kwargs):
        super().__init_subclass__(**kwargs)
        # Auto-derive `name` from the class name unless the subclass set one explicitly.
        if "name" not in cls.__dict__:
            cls.name = _titleize(cls.__name__)

    # A controller reports through the controller calls alone: the runtime's output answers the peripheral ones too
    output: ControllerOutput = LoggingControllerOutput()

    def __init__(self, platform: Platform, *, settings: TSettings | None = None):
        """``settings`` hold until the user changes them (the runtime keeps them): the defaults of ``Settings`` without.
        Keep these parameters when you override it."""
        self.platform = platform
        self.settings = settings if settings is not None else self.Settings()

    # Abstract

    @property
    @abstractmethod
    def discoveries(self) -> dict[UUID, Discovery]:
        """
        Returns the current set of unpaired, discoverable devices as a cached snapshot.
        The ID for a given physical device must remain stable.
        Do not trigger any scanning here — only return already-cached data.
        """
        # TODO: save datetime and remove expired
        return {}

    name: str
    """
    Human-readable name of the integration (e.g. "HomeKit", "ZigBee").

    Auto-derived from the controller class name by default (``HueController`` -> "Hue",
    ``ZigBeeController`` -> "Zig Bee"), so you usually don't set it. Set it on your subclass
    only to override the casing/wording:

        class ZigBeeController(AbstractController[Device, Parameter]):
            name = "ZigBee"

    It identifies the integration, so it's a constant of the class rather than per-instance
    state: its `slug()` is the controller's ``key``, which the runtime knows it by and the
    platform scopes its devices (``Device.integration``) and documents folder by.
    """

    @property
    def key(self) -> str:
        return self.slug()

    needs: Sequence[Need] = ()
    """What the integration requires from its environment: everything external, which something else must provide —
    radios (``Need("zigbee", ["ezsp"])``), the Bluetooth router (`BLE_ROUTER`), DNS-SD (`ZEROCONF`), SSDP
    (`UPNP_SSDP`) and the services its integration provides next to it. Bound ones arrive in ``self.peripherals``
    keyed by family, an in-process one typed by its need: ``self.peripherals.instance(BLE_ROUTER)``; in library mode
    hand them over yourself. A
    required need that can't be bound keeps the integration from starting (the Hub tells the user what it waits for, the
    log why); an optional one arrives once its provider runs, as it appears (`needed_peripheral_did_change`). Never need
    raw Bluetooth: the router holds every radio."""

    async def needed_peripheral_did_change(self, change: PeripheralChange) -> bool:
        """A bound need was lost, appeared, or moved; ``self.peripherals`` is already updated.

        Return True when handled in place (e.g. Matter keeps working over IP without Thread).
        False (the default) restarts the integration. A lost required need stops it instead, until it is back.
        """
        return False

    async def settings_did_change(self, before: TSettings) -> bool:
        """The integration's settings changed; ``self.settings`` already holds the new ones.

        Return True when applied in place; False (the default) restarts the integration.
        """
        return False

    async def platform_facts_did_change(self, before: Platform) -> bool:
        """The host's facts changed (region, Wi-Fi, Thread network); ``self.platform`` holds the new ones.

        Return True (the default) when they don't concern it or were applied in place; False restarts the
        integration. One that reads them only when it acts (pairing a device) needs no override.
        """
        return True

    async def import_inspect(self, source: ImportSource) -> ImportOffer:
        """What this blob offers to import (a Zigbee coordinator backup: its network and each device), for the user to
        pick from. ValueError for a blob it can't read; NotImplementedError when it imports nothing."""
        raise NotImplementedError(f"{self.name} has nothing to import")

    async def import_data(self, source: ImportSource, parts: Collection[ImportPart], mode: ImportMode) -> ImportReport:
        """Apply only the picked parts of the blob, offered by `import_inspect`. Taking over another controller's
        network (its devices go on working without re-pairing) means the old controller has to be retired."""
        raise NotImplementedError(f"{self.name} has nothing to import")

    async def perform_error_action(self, error_id: str, action_id: str):
        """The user picked ``action_id`` of the `IntegrationError` ``error_id`` it reported (`ErrorAction`): resolve it.
        LookupError for an error or an action it doesn't have."""
        raise LookupError(f"{self.key} has no action {action_id!r} for {error_id!r}")

    # TODO: review if these two are needed, test the implementation

    @property
    def device_type(self) -> type[TDevice]:
        """Override to return a Device subclass. Hub will deserialize devices into this type before passing them to other controller methods."""
        return cast(type[TDevice], Device)

    @property
    def device_state_type(self) -> type[TDeviceState]:
        """Override to return a DeviceState subclass. Hub will validate the pairing draft into this type before passing it to ``pair_device``."""
        return cast(type[TDeviceState], DeviceState)

    @property
    def parameter_type(self) -> type[TParameter]:
        """Override to return a Parameter subclass. Hub will deserialize parameters into this type before passing them to other controller methods."""
        return cast(type[TParameter], Parameter)

    # Lifecycle

    @abstractmethod
    async def start(self):
        """
        Starts the integration. Called by the runtime once its required needs are bound to what runs, and again after a stop: a restart, a hook it didn't take, a retry after a failure, the user enabling it.
        Register discovery services, subscribe to events, and check the status of already-paired devices here. Raise when it can't start: it is tried again later, then failed.
        """

    @abstractmethod
    async def stop(self):
        """
        Stops the integration. Called by the runtime on Hub shutdown, when it is disabled, loses a required need or restarts, and after a start that failed or was cut short.
        Cancel running tasks and release all held resources, also after a partial start, and leave the object clean for the next ``start``: nothing in flight (a pairing) may take resources after it.
        """

    # Hub -> device

    async def start_pairing_window(self, duration_sec: int, credentials: ProvidedCredentials | None = None):  # noqa: B027  (optional no-op hook, not abstract)
        """
        Temporarily enables protocol-level discovery mechanisms that are not continuously active. Must only be used when default continuous discovery options aren't available or are insufficient. Does not affect, nor does use always-on discovery channels such as mDNS or SSDP.

        Used to trigger short-lived scan/inquiry modes for transports that require explicit activation
        (e.g. Zigbee permit-join style discovery, BLE scan bursts, proprietary radios).

        Devices discovered during this window may be eligible for onboarding via the pairing API.

        If devices are not successfully paired within the window, they must be disconnected.
        """
        pass

    async def stop_pairing_window(self):  # noqa: B027  (optional no-op hook, not abstract)
        """
        Closes the window ``start_pairing_window`` opened before its duration ends (the user stopped the search). Safe to call when none is open, or while a device is being included: leave that device to finish or fail, as when the window times out.

        The Hub tells the user a window can be closed early only when this is overridden, and opened at all only when ``start_pairing_window`` is: override both, or neither.
        """
        pass

    @abstractmethod
    async def pair_device(
        self, discovery: Discovery, draft: TDeviceState, credentials: ProvidedCredentials | None
    ) -> TDeviceState:
        """
        Pairs a discovered device to the Hub and returns ``draft`` filled in. Called when the user initiates pairing
        from the UI.

        The Hub builds ``draft`` (no record exists yet): the user's fields (name, room, icon, category, note), ``id``
        the Hub's own (read-only: never change it), ``physical_id`` the discovery's id as a placeholder, ``integration``
        this controller's key. When the user picked an existing record to pair onto, it carries that record's data,
        its ``id``, ``physical_id`` and ``integration_data`` included: decide what in it is stale. An ``icon`` or
        ``category`` the user left empty may be filled in with what the device says about itself.

        Establish the device's identity and trust only: its ``physical_id`` (``device_uuid``, what you look the device
        up by from now on), ``integration_data`` (keys, addresses), ``available``, and return it. Leave ``parameters``
        to ``fetch``: the Hub saves the draft, reports it connected if you set it ``available``, and calls ``fetch``,
        whose result gives the device its parameters. So:

        - don't use the device repository: nothing is saved during pairing;
        - report nothing about this device (no ``controller_did_connect_device``, no events) until the Hub saved it;
        - once the ``physical_id`` is known, call ``check_device_id`` before anything irreversible: it confirms no
          other record holds this device already;
        - don't map parameters, read values or subscribe: the Hub calls ``fetch`` for that right after the save;
        - keep what the device needs from now on (a key just set on it) in ``integration_data``, filled in *before*
          each irreversible step: it is saved with the device, so no storage of your own is needed.

        Just raise on failure: on any failure but a refused id, and when the Hub fails to save what you return, it
        calls ``unpair(draft)`` with the draft as far as you filled it, which undoes the partial pairing.

        Idempotent: called again after a failed or rolled-back attempt, bring the device to a
        known-good paired state from whatever the last one left. Check each step and redo only what is missing or
        stale (a key already set is checked, not set again), so a device found already paired is confirmed and
        returned, not refused.

        Raise when it can't pair (`MissingCredentialsError` before touching the device when credentials are lacking).
        """

    @abstractmethod
    async def unpair(self, device: TDevice):
        """
        Unpairs a device from the Hub. Called when the user initiates removal from the UI.

        Also the rollback of a failed pairing: the Hub calls it with the draft as ``pair_device`` left it, at any
        stage. Undo everything pairing did, in reverse order (a key set on the device, the pairing it holds, its place
        on the network or fabric). Tolerate any partial state, never wait for the user, and go as far as you can: it
        is best effort, within the Hub's timeout.

        Calling it again must work: on a device already unpaired, or never fully paired, it does nothing more.

        Talk to the device only: the Hub alone decides whether to delete the record and its ``integration_data``. When
        the device can't be reached to undo its pairing, raise `DeviceUnreachableError` and change nothing else.
        """

    @abstractmethod
    async def identify(self, device: TDevice, seconds: int = 5):
        """
        Asks the device to produce an identifying signal (e.g. blink a light, play a sound).
        Called when the user triggers identification from the UI.
        For ``seconds``, where the protocol can say how long; the others ignore it.
        """

    @abstractmethod
    async def fetch(self, device: TDevice) -> TDeviceState | None:
        """
        Reads the whole device and brings it to a known-good state; called right after pairing, on a manual refresh,
        and to revive a device that is unavailable. Idempotent:

        - return the device as it is now: ``device`` with its full ``parameters`` list (ids from ``parameter_uuid``,
          current values) and ``available``. The Hub creates the parameters on the first fetch, then compares each one
          with what it stored: new and gone parameters, changed values. The Hub saves it. Report none of it as
          events: those are for changes the device starts itself;
        - check its event subscription and subscribe again only when it is gone, never a second one;
        - finish in bounded time; return ``None`` when the device doesn't answer (a sleeping battery device): not a
          failure, the Hub keeps what it has.
        """

    @abstractmethod
    async def send_command(self, command: DeviceCommand, device: TDevice, parameter: TParameter):
        """
        Sends a control command targeting a specific device parameter.
        Called by the Hub when the user or an automation changes a parameter value.

        Raise a `DeviceError` family on an expected failure, wrapping the library's error with ``from error``:
        `DeviceUnreachableError` when the device doesn't answer, `IntegrationUnavailableError` when the radio or server
        is down, `DeviceNotFoundError` when the device is unknown, `InvalidCommandError` when the command can't be
        built, `CommandRejectedError` when the device answers with a failure status. Let anything else propagate.
        """

    # helpers / services

    @final
    @classmethod
    def slug(cls) -> str:
        """Slugified name of the integration: the controller's ``key``, which the runtime and the Hub know it by and its
        devices and documents folder are scoped by.
        """
        slug = slugify(cls.name)
        if not slug:
            raise ValueError(
                f"{cls.__name__}'s name {cls.name!r} has no letters or digits to build a slug from. {_NAME_HELP}"
            )
        return slug

    @final
    def namespace_uuid(self) -> UUID:
        """Namespace UUID for the integration - used to generate device and parameter UUIDs"""
        return UUID(int=0)  # TODO: consider basing it on hub's mac address

    @final
    def integration_uuid(self) -> UUID:
        """Unique identifier of the integration"""
        return uuid5(self.namespace_uuid(), self.key)

    @final
    def device_uuid(self, raw: str | bytes, strip: str = ":-") -> UUID:
        """The ``physical_id`` of a device from what is unique to it (MAC, serial number), seeded by the integration:
        a name or an address two devices share gives them the same id, and the second can't be paired. A string is
        normalised (lowercased, whitespace and every char in ``strip`` dropped) so "AA:BB-cc" and "aabbcc" agree;
        bytes (a raw MAC or UUID) are taken as they are."""
        return uuid5(self.integration_uuid(), _normalised(raw, strip))

    @final
    async def check_device_id(self, physical_id: UUID, draft: TDeviceState):
        """Raises `DeviceIdTakenError` when another record holds ``physical_id``, the one ``pair_device`` gives the
        device ``draft`` pairs. The record the user picked to pair onto (``draft.id``, its Hub id) is not another.
        Optional: call it in ``pair_device`` as soon as the physical id is known, before anything irreversible."""
        await self.platform.check_device_id(physical_id, draft)

    @final
    def parameter_uuid(self, physical_id: UUID, raw: str | bytes, strip: str = ":-") -> UUID:
        """The id of a parameter from an identifier unique within its device, seeded by the device's ``physical_id``
        (stable and known from protocol data alone, unlike the Hub's ``id``); normalised as in ``device_uuid``."""
        return uuid5(physical_id, _normalised(raw, strip))

    # def add_service_coroutine(self, coroutine: Callable[[], Awaitable]): ... # FUTURE

    # def add_service_thread(self, thread: Thread): ... # FUTURE

    # def schedule_task(self, callback: Callable[[], Awaitable] | Callable[[], Any], interval: float): ... # FUTURE

    # def search_native_parameter(self, name: str) -> Parameter | None: ... # FUTURE


def _normalised(raw: str | bytes, strip: str) -> str | bytes:
    if isinstance(raw, bytes):
        return raw
    return "".join(char for char in raw.lower() if not char.isspace() and char not in strip)
