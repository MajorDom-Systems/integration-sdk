"""Errors an integration raises for the Hub (and through it the app) to act on."""

import re
from typing import ClassVar
from uuid import UUID

_TYPE = re.compile(r"[a-z][a-z0-9]*(?:_[a-z0-9]+)*")


class MissingCredentialsError(LookupError):
    """The Hub lacks credentials of ``type`` to pair a device, e.g. a Hub on Ethernet has no Wi-Fi to give a node.

    Raised before the device is touched; the Hub answers the pairing request with it (422 ``missing_credentials``,
    carrying ``type`` and the kept device id), so the app can ask the user for them and pair again. ``type`` is a
    lower_snake_case string kept open for integrations: the known ones are the class constants below; an integration
    documents any custom one it raises. The app maps it to an enum.
    """

    WIFI: ClassVar[str] = "wifi"
    THREAD: ClassVar[str] = "thread"

    def __init__(self, type: str = WIFI):
        if not _TYPE.fullmatch(type):
            raise ValueError(f"Credentials type must be lower_snake_case, got {type!r}")
        self.type = type
        super().__init__(f"Missing credentials: {type}")


class DeviceIdTakenError(Exception):
    """Another device record already holds ``physical_id``, the one a pairing would give its device.

    Raised by `AbstractController.check_device_id` before anything irreversible is done to the device; the Hub refuses
    the pairing with it and does not roll it back (nothing ran). It carries the record found: its Hub ``device_id``,
    ``name`` and whether it ``is_paired`` (an unpaired one is a record kept after its device was removed), so the app
    can offer to pair onto that record instead.
    """

    def __init__(self, physical_id: UUID, device_id: UUID, name: str, is_paired: bool):
        self.physical_id = physical_id
        self.device_id = device_id
        self.name = name
        self.is_paired = is_paired
        state = "paired" if is_paired else "unpaired"
        super().__init__(f"Physical id {physical_id} is taken by {name!r} ({device_id}, {state})")


class DeviceError(Exception):
    """An expected failure of an operation on a device; its message is shown to the user.

    Raise one of the families below, not this base, wrapping the library's error with ``from error`` at the integration
    boundary: no answer from the device is `DeviceUnreachableError`, an answer with a failure status is
    `CommandRejectedError`, and a command never sent is `InvalidCommandError` or `DeviceNotFoundError`. Anything else
    is a bug and is left to propagate: the Hub logs it with its traceback. ``code`` is what the Hub and the app know the
    family by.
    """

    code: ClassVar[str] = "device_error"


class DeviceUnreachableError(DeviceError, ConnectionError):
    """The device did not answer: it is off, out of range or asleep, or the request timed out.

    From ``unpair`` the controller changes nothing else, the record and its ``integration_data`` included: the app
    offers to forget the device instead, which may then need a manual factory reset to pair again.
    """

    code: ClassVar[str] = "device_unreachable"


class IntegrationUnavailableError(DeviceUnreachableError):
    """The integration can't reach any device: its radio or server is down, or it isn't running."""

    code: ClassVar[str] = "integration_unavailable"


class DeviceNotFoundError(DeviceError, LookupError):
    """The integration or the Hub doesn't know the device, e.g. it left the network or its pairing is gone."""

    code: ClassVar[str] = "device_not_found"


class InvalidCommandError(DeviceError, ValueError):
    """The command can't be sent: the value is invalid, or the parameter is read-only or missing on the device."""

    code: ClassVar[str] = "invalid_command"


class CommandRejectedError(DeviceError):
    """The device answered the command with a failure status; the message carries it."""

    code: ClassVar[str] = "command_rejected"
