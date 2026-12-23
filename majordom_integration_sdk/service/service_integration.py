"""An integration whose role isn't controlling devices, and what it reports to the Hub."""

from __future__ import annotations

import logging
from typing import Any, Protocol

from pydantic import BaseModel
from slugify import slugify

from majordom_integration_sdk.controller.output import IntegrationError
from majordom_integration_sdk.peripherals.peripheral import LoggingPeripheralOutput, Peripheral, PeripheralOutput

logger = logging.getLogger(__name__)


class ServiceOutput(Protocol):
    """What a `ServiceIntegration` tells the Hub through its ``output``, which takes what every peripheral tells too
    (`PeripheralOutput`, the runtime's)."""

    async def service_did_encounter_error(self, service: ServiceIntegration, error: IntegrationError):
        """A problem the user can act on (a token refused), in plain language; as
        ``ControllerOutput.controller_did_encounter_error``: active until resolved or until the service stops, and one
        that isn't ``is_still_running`` stops it, to be started again after each of the runtime's retry delays."""
        ...

    async def service_did_resolve_error(self, service: ServiceIntegration, error_id: str):
        """The problem reported with ``error_id`` is gone. Resolving an id that isn't active does nothing."""
        ...


class HostedServiceOutput(PeripheralOutput, ServiceOutput, Protocol):
    """The ``output`` of a service that runs: the runtime hears of its lifecycle, the Hub the rest."""


class LoggingServiceOutput(LoggingPeripheralOutput):
    """Nothing runs the service (library mode, a test): what it reports is logged."""

    async def service_did_encounter_error(self, service: ServiceIntegration, error: IntegrationError):
        logger.error(f"{service.key}: {error.id}: {error.message}")

    async def service_did_resolve_error(self, service: ServiceIntegration, error_id: str):
        logger.info(f"{service.key}: {error_id} resolved")


class ServiceIntegration[S: BaseModel = Any](Peripheral[S]):
    """An integration that serves the home instead of controlling devices: a messenger (`Messenger`), a VPN, a bridge
    to another ecosystem. Not to be confused with `Service`, a container an integration runs.

    It is a `Peripheral` like any other, exported by its package's ``peripherals(platform)`` and run by the runtime:
    declare its options as a nested ``class Settings(BaseModel)`` named as the type parameter, set up in ``start``,
    release in ``stop``. The Hub lists it among the integrations and shows its settings and errors in the app.

    One the user hasn't set up yet (no token) isn't broken: tell ``output.peripheral_did_stop`` from ``start`` and
    return. It then waits, without an error, until its settings change.
    """

    output: HostedServiceOutput = LoggingServiceOutput()

    @property
    def key(self) -> str:
        return slugify(self.name)
