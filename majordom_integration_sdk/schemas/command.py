from typing import Any
from uuid import UUID

from .base import Base


class DeviceCommand(Base):
    device_id: UUID
    parameter_id: UUID
    value: Any


class Author(Base):
    """Who asks for a command, as the peripheral that passes it on knows them."""

    user_id: UUID | None = None  # the MajorDom user the sender is linked to, if any
    sender_id: str | None = None  # as the peripheral's side calls them, e.g. a Telegram user's id
    sender_name: str | None = None
