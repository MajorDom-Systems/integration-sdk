"""How the model of settings or of an automation's action marks its fields for the form the app makes of it."""

from enum import StrEnum
from typing import Annotated
from uuid import UUID

from pydantic import Field


class SettingsExtraField(StrEnum):
    """The JSON schema keywords a field is marked with: ``Field(json_schema_extra={Extra.read_only: True})``
    with ``from majordom_integration_sdk import SettingsExtraField as Extra``."""

    read_only = "readOnly"  # the peripheral fills it in itself; never the user, never kept
    write_only = "writeOnly"  # the user sets it, nothing reads it back: a secret
    picker = "picker"  # what of the home the value names: the app lets the user pick it


DeviceUUID = Annotated[UUID, Field(json_schema_extra={SettingsExtraField.picker: "device"})]
RoomUUID = Annotated[UUID, Field(json_schema_extra={SettingsExtraField.picker: "room"})]
UserUUID = Annotated[UUID, Field(json_schema_extra={SettingsExtraField.picker: "person"})]
