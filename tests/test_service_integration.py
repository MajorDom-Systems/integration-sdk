import asyncio

import pytest
from pydantic import BaseModel, ValidationError

from majordom_integration_sdk import IntegrationError, Messenger, ServiceIntegration
from majordom_integration_sdk.runtime import PeripheralState, Runtime, StatusKind
from majordom_integration_sdk.service import ButtonPress, Chat, ChatCommand, Message, MessageButton, SentMessage
from majordom_integration_sdk.testing import FakeMessenger, RecordingServiceOutput, build_test_platform


class Tunnel(ServiceIntegration["Tunnel.Settings"]):
    name = "My Tunnel"

    class Settings(BaseModel):
        token: str = ""

    async def start(self):
        if not self.settings.token:
            await self.output.peripheral_did_stop(self)
        elif self.settings.token == "refused":
            error = IntegrationError("token-refused", "The token was refused.", is_still_running=False)
            await self.output.service_did_encounter_error(self, error)


@pytest.fixture
async def run(tmp_path, monkeypatch):
    runtimes = []

    async def start(*peripherals, output=None):
        runtime = Runtime(
            tmp_path, peripherals, platform=build_test_platform(), service_output=output, retry_delays=(0.01,)
        )
        runtimes.append(runtime)
        await runtime.start()
        return runtime

    yield start
    for runtime in runtimes:
        await runtime.stop()


async def _reaches(runtime, peripheral, state, kind=None):
    async with asyncio.timeout(2):
        while (status := runtime.status(peripheral)).state != state or (kind and status.kind != kind):
            await asyncio.sleep(0.005)


async def test_a_service_not_set_up_waits_until_its_settings_change(run):
    runtime = await run(tunnel := Tunnel(), output=(output := RecordingServiceOutput()))
    assert runtime.peripheral("my-tunnel") is tunnel
    await _reaches(runtime, tunnel, PeripheralState.WAITING, StatusKind.STOPPED_ITSELF)
    await runtime.update_settings(tunnel, {"token": "good"})
    await _reaches(runtime, tunnel, PeripheralState.RUNNING)
    assert output.errors == {}


async def test_a_service_that_cant_go_on_fails_with_its_message(run):
    tunnel = Tunnel()
    tunnel.settings = Tunnel.Settings(token="refused")
    runtime = await run(tunnel, output=(output := RecordingServiceOutput()))
    await _reaches(runtime, tunnel, PeripheralState.FAILED, StatusKind.GAVE_UP)
    assert runtime.status(tunnel).detail == "The token was refused."
    assert output.errors["token-refused"].message == "The token was refused."


async def test_what_a_messenger_hears_reaches_the_host(run):
    messenger = FakeMessenger(chats=[Chat(id="1", name="Home")])
    assert isinstance(messenger, Messenger)
    await run(messenger, output=(output := RecordingServiceOutput()))
    sent = await messenger.send(Message(text="Hi", buttons=[MessageButton(id="x", label="Open")]), "1")
    press, command = ButtonPress(button="x", message=sent, by="Ann"), ChatCommand(name="menu", chat="1", by="Ann")
    await messenger.output.messenger_did_press_button(messenger, press)
    await messenger.output.messenger_did_receive_command(messenger, command)
    await messenger.output.service_did_resolve_error(messenger, "none")
    assert (output.presses, output.commands) == ([press], [command])
    assert sent == SentMessage(chat="1", id="1")


async def test_without_a_host_it_logs():
    messenger = FakeMessenger()
    sent = SentMessage(chat="1", id="1")
    await messenger.output.messenger_did_press_button(messenger, ButtonPress(button="x", message=sent, by="Ann"))
    await messenger.output.messenger_did_receive_command(messenger, ChatCommand(name="menu", chat="1", by="Ann"))
    await messenger.output.service_did_encounter_error(messenger, IntegrationError("a", "b"))
    await messenger.output.service_did_resolve_error(messenger, "a")
    await messenger.output.peripheral_did_stop(messenger)


@pytest.mark.parametrize("button", ["", "x" * 65, "ü", "a b"])
def test_a_button_id_fits_every_messenger(button):
    with pytest.raises(ValidationError):
        MessageButton(id=button, label="Open")
