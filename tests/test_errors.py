"""The errors an integration raises for the Hub to act on."""

from uuid import UUID

import pytest

from majordom_integration_sdk import (
    CommandRejectedError,
    DeviceError,
    DeviceIdTakenError,
    DeviceNotFoundError,
    DeviceUnreachableError,
    IntegrationUnavailableError,
    InvalidCommandError,
    MissingCredentialsError,
)


def test_the_type_defaults_to_wifi():
    assert MissingCredentialsError().type == MissingCredentialsError.WIFI == "wifi"


def test_the_known_types():
    assert MissingCredentialsError.THREAD == "thread"


def test_the_message_carries_the_type():
    assert str(MissingCredentialsError("thread")) == "Missing credentials: thread"


def test_a_custom_type_is_accepted():
    assert MissingCredentialsError("zigbee_network_key").type == "zigbee_network_key"


@pytest.mark.parametrize("type_", ["", "WiFi", "wi-fi", "thread network", "_wifi", "wifi_", "1wifi"])
def test_the_type_is_lower_snake_case(type_: str):
    with pytest.raises(ValueError):
        MissingCredentialsError(type_)


def test_the_hub_already_handles_it_as_a_lookup_error():
    assert issubclass(MissingCredentialsError, LookupError)


def test_a_taken_device_id_carries_the_record_holding_it():
    physical_id, device_id = UUID(int=1), UUID(int=2)
    error = DeviceIdTakenError(physical_id, device_id, "Lamp", is_paired=True)
    assert (error.physical_id, error.device_id, error.name, error.is_paired) == (physical_id, device_id, "Lamp", True)
    assert str(error) == f"Physical id {physical_id} is taken by 'Lamp' ({device_id}, paired)"


@pytest.mark.parametrize(
    ("error", "builtin", "code"),
    [
        (DeviceUnreachableError, ConnectionError, "device_unreachable"),
        (IntegrationUnavailableError, DeviceUnreachableError, "integration_unavailable"),
        (DeviceNotFoundError, LookupError, "device_not_found"),
        (InvalidCommandError, ValueError, "invalid_command"),
        (CommandRejectedError, DeviceError, "command_rejected"),
    ],
)
def test_each_device_error_family_has_a_code_and_stays_a_builtin(error: type[DeviceError], builtin: type, code: str):
    """The code is what the Hub and the app know the family by; the builtin base keeps existing handlers working."""
    assert issubclass(error, DeviceError)
    assert issubclass(error, builtin)
    assert error.code == error("x").code == code
