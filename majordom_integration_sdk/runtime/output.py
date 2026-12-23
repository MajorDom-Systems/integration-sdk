"""The one ``output`` every peripheral of a runtime shares."""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from typing import TYPE_CHECKING, Any
from uuid import UUID

from majordom_integration_sdk.controller.output import ControllerOutput, IntegrationError
from majordom_integration_sdk.peripherals import Peripheral
from majordom_integration_sdk.schemas.device import Discovery
from majordom_integration_sdk.schemas.event import Event
from majordom_integration_sdk.schemas.notification import Notification
from majordom_integration_sdk.service import ButtonPress, ChatCommand, Messenger, MessengerOutput, ServiceIntegration

if TYPE_CHECKING:
    from majordom_integration_sdk.controller.output import AnyController
    from majordom_integration_sdk.runtime.runtime import Runtime


class HostOutput(ControllerOutput, MessengerOutput):
    """What every peripheral of a runtime tells, as its ``output``: its lifecycle goes to the runtime, a controller's
    reports to ``controller_output`` and a service's to ``service_output`` (both the Hub). One that can't go on (an
    error not ``is_still_running``) fails in the runtime too, and a controller that changed what it provides has the
    runtime read it again."""

    def __init__(self, runtime: Runtime, controller_output: ControllerOutput, service_output: MessengerOutput):
        self.runtime, self.controller_output, self.service_output = runtime, controller_output, service_output

    # PeripheralOutput

    async def peripheral_did_change_provided(self, peripheral: Peripheral):
        await self.runtime.peripheral_did_change_provided(peripheral)

    async def peripheral_did_learn(self, peripheral: Peripheral, facts: Mapping[str, Any]):
        await self.runtime.peripheral_did_learn(peripheral, facts)

    async def peripheral_did_stop(self, peripheral: Peripheral):
        await self.runtime.peripheral_did_stop(peripheral)

    async def peripheral_did_fail(self, peripheral: Peripheral, reason: str):
        await self.runtime.peripheral_did_fail(peripheral, reason)

    # MessengerOutput

    async def service_did_encounter_error(self, service: ServiceIntegration, error: IntegrationError):
        await self.service_output.service_did_encounter_error(service, error)
        if not error.is_still_running:
            await self.runtime.peripheral_did_fail(service, error.message)

    async def service_did_resolve_error(self, service: ServiceIntegration, error_id: str):
        await self.service_output.service_did_resolve_error(service, error_id)

    async def messenger_did_press_button(self, messenger: Messenger, press: ButtonPress):
        await self.service_output.messenger_did_press_button(messenger, press)

    async def messenger_did_receive_command(self, messenger: Messenger, command: ChatCommand):
        await self.service_output.messenger_did_receive_command(messenger, command)

    # ControllerOutput

    async def controller_did_receive_discovery(self, controller: AnyController, discovery: Discovery):
        await self.controller_output.controller_did_receive_discovery(controller, discovery)

    async def controller_did_update_discovery(self, controller: AnyController, discovery: Discovery):
        await self.controller_output.controller_did_update_discovery(controller, discovery)

    async def controller_did_lose_discovery(self, controller: AnyController, discovery_id: UUID):
        await self.controller_output.controller_did_lose_discovery(controller, discovery_id)

    async def controller_did_connect_device(
        self, controller: AnyController, *, physical_id: UUID | None = None, device_id: UUID | None = None
    ):
        if physical_id:
            await self.controller_output.controller_did_connect_device(controller, physical_id=physical_id)
        elif device_id:
            await self.controller_output.controller_did_connect_device(controller, device_id=device_id)

    async def controller_did_lose_device(
        self, controller: AnyController, *, physical_id: UUID | None = None, device_id: UUID | None = None
    ):
        if physical_id:
            await self.controller_output.controller_did_lose_device(controller, physical_id=physical_id)
        elif device_id:
            await self.controller_output.controller_did_lose_device(controller, device_id=device_id)

    async def controller_did_receive_events(self, controller: AnyController, events: Iterable[Event]):
        await self.controller_output.controller_did_receive_events(controller, events)

    async def controller_did_encounter_error(self, controller: AnyController, error: IntegrationError):
        await self.controller_output.controller_did_encounter_error(controller, error)
        if not error.is_still_running:
            await self.runtime.peripheral_did_fail(controller, error.message)

    async def controller_did_resolve_error(self, controller: AnyController, error_id: str):
        await self.controller_output.controller_did_resolve_error(controller, error_id)

    async def controller_did_emit_notification(self, controller: AnyController, notification: Notification):
        await self.controller_output.controller_did_emit_notification(controller, notification)

    async def controller_did_change_provided(self, controller: AnyController):
        await self.runtime.peripheral_did_change_provided(controller)
