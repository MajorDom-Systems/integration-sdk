"""The MajorDom wire protocol — the device/parameter models shared between an integration
and the Hub.

Scope is deliberately the device domain: devices, parameters, pairing/discovery, commands,
and parameter-change reports. Hub-only concerns (rooms, houses, users, the websocket
protocol) and the automation event bus live in the Hub, not here.
"""

from .base import Base, NonEmptyStr, StrEnum, StrIdentifiable, UUIdentifable
from .command import Author, DeviceCommand
from .credentials import CredentialsOption, CredentialsType, CredentialsValue, ProvidedCredentials, WifiCredentials
from .device import (
    Device,
    DeviceCategory,
    DeviceCreate,
    DeviceDataModel,
    DeviceInfo,
    DevicePair,
    DevicePatch,
    DeviceState,
    Discovery,
    ProductIdentity,
)
from .event import DeviceParameterChange, Event
from .parameter import (
    Parameter,
    ParameterDataType,
    ParameterRole,
    ParameterState,
    ParameterUnit,
    ParameterVisibility,
    ParameterVisibilityPatch,
)
from .schedule import LAST_DAY, Schedule, bit_set

__all__ = [
    # base
    "Base",
    "NonEmptyStr",
    "StrEnum",
    "StrIdentifiable",
    "UUIdentifable",
    # command / events
    "Author",
    "DeviceCommand",
    "Event",
    "DeviceParameterChange",
    # credentials
    "CredentialsOption",
    "CredentialsType",
    "CredentialsValue",
    "ProvidedCredentials",
    "WifiCredentials",
    # device
    "Device",
    "DeviceCategory",
    "DeviceCreate",
    "DeviceDataModel",
    "DeviceInfo",
    "DevicePair",
    "DevicePatch",
    "DeviceState",
    "Discovery",
    "ProductIdentity",
    # parameter
    "Parameter",
    "ParameterDataType",
    "ParameterRole",
    "ParameterState",
    "ParameterUnit",
    "ParameterVisibility",
    "ParameterVisibilityPatch",
    # schedule
    "LAST_DAY",
    "Schedule",
    "bit_set",
]
