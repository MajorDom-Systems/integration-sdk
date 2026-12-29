from typing import Any
from uuid import UUID

from .base import Base


class Event(Base):
    """Something that happened, of a device or anything else: weather, a word heard. Subclass it for a kind of your own.

    Delivered through :meth:`EventOutput.peripheral_did_receive_events`; automations can start from it.
    """


class DeviceParameterChange(Event):
    """A device reported that one of its parameters changed to a new value.

    Mirrors :class:`DeviceCommand`'s shape (``parameter_id``, ``value``) but flows the other direction — device → Hub,
    so it names the device by its ``physical_id``: the integration knows no other.
    """

    physical_id: UUID
    parameter_id: UUID
    value: Any
