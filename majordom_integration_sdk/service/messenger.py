"""A service that carries messages between the Hub and people in chats: Telegram, Matrix, …"""

from __future__ import annotations

import logging
from abc import abstractmethod
from collections.abc import Sequence
from typing import Any, Protocol

from pydantic import BaseModel, Field

from majordom_integration_sdk.schemas.base import Base

from .service_integration import HostedServiceOutput, LoggingServiceOutput, ServiceIntegration, ServiceOutput

logger = logging.getLogger(__name__)

MAX_BUTTON_ID = 64  # bytes: what Telegram carries with a button


class MessageError(Exception):
    """A message wasn't delivered; the text says why, for the user."""


class Chat(Base):
    """Where a messenger may write and be answered from: a person or a group. ``id`` is the messenger's own."""

    id: str
    name: str = ""
    can_control: bool = False  # it may open the Hub's menu, and through it control the whole home


class MessageButton(Base):
    id: str = Field(min_length=1, max_length=MAX_BUTTON_ID, pattern=r"^[\x21-\x7e]+$")  # the Hub's: it says nothing
    label: str


class Message(Base):
    """What to show. A messenger shortens what is too long for it, and leaves out what it can't carry."""

    text: str
    buttons: list[MessageButton] = []  # one below the other
    picture: bytes | None = None  # JPEG
    is_silent: bool = False  # arrives without a sound


class SentMessage(Base):
    """A message in a chat, to update it or answer to it later."""

    chat: str
    id: str
    has_picture: bool = False


class ButtonPress(Base):
    button: str  # the `MessageButton.id`
    message: SentMessage
    by: str  # the name of who pressed, as the messenger shows it


class ChatCommand(Base):
    """A command somebody wrote in a chat, without its slash: ``menu``."""

    name: str
    chat: str
    by: str


class MessengerOutput(ServiceOutput, Protocol):
    """What a `Messenger` tells the Hub. Only of the chats in its settings: anybody can write to a bot."""

    async def messenger_did_press_button(self, messenger: Messenger, press: ButtonPress):
        """Somebody pressed a button under a message. Returns at once: what the button does is told in the chat."""
        ...

    async def messenger_did_receive_command(self, messenger: Messenger, command: ChatCommand): ...


class HostedMessengerOutput(HostedServiceOutput, MessengerOutput, Protocol): ...


class LoggingMessengerOutput(LoggingServiceOutput):
    async def messenger_did_press_button(self, messenger: Messenger, press: ButtonPress):
        logger.info(f"{messenger.key}: {press.by} pressed {press.button}")

    async def messenger_did_receive_command(self, messenger: Messenger, command: ChatCommand):
        logger.info(f"{messenger.key}: {command.by} sent /{command.name}")


class Messenger[S: BaseModel = Any](ServiceIntegration[S]):
    """Subclass it with the messenger's own protocol. The Hub decides what is said, to which chat, and what a press
    does; a messenger only carries it, and guards the door: a press or a command from a chat that isn't in ``chats``
    never reaches ``output``, nor does one made while it couldn't listen (an old press must not open a gate)."""

    output: HostedMessengerOutput = LoggingMessengerOutput()

    @property
    @abstractmethod
    def chats(self) -> Sequence[Chat]:
        """The chats the user allowed in its settings."""

    @abstractmethod
    async def send(self, message: Message, chat: str, *, reply_to: SentMessage | None = None) -> SentMessage:
        """Send ``message`` to ``chat``, by its id. `MessageError` when it can't be delivered."""

    @abstractmethod
    async def update(self, sent: SentMessage, message: Message):
        """Replace the text and the buttons of a message sent before; its picture stays. `MessageError` when it
        can't."""

    @abstractmethod
    async def remove_buttons(self, sent: SentMessage):
        """Take the buttons off a message, its text unknown (sent before the Hub restarted). `MessageError` when it
        can't."""
