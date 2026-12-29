"""Schema behaviour that the SDK owns — pythonic parameter values, generic over the value type V."""

from uuid import uuid4

import pytest
from factories import make_device_state
from pydantic import BaseModel

from majordom_integration_sdk import DeviceUUID, RoomUUID, UserUUID
from majordom_integration_sdk.schemas import DeviceCategory
from majordom_integration_sdk.schemas.device import DevicePatch, DeviceState, Discovery
from majordom_integration_sdk.schemas.parameter import (
    ParameterDataType,
    ParameterRole,
    ParameterState,
    ParameterVisibility,
)


def _state(data_type: ParameterDataType, **kw) -> ParameterState:
    return ParameterState(
        id=uuid4(),
        name="p",
        data_type=data_type,
        role=ParameterRole.control,
        visibility=ParameterVisibility.user,
        integration_data=None,
        **kw,
    )


def test_scalar_value_is_pythonic_and_roundtrips():
    for dt, v in [
        (ParameterDataType.integer, 5),
        (ParameterDataType.bool, True),
        (ParameterDataType.decimal, 1.5),
        (ParameterDataType.string, "hi"),
    ]:
        s = _state(dt, value=v)
        assert s.value == v
        assert ParameterState.model_validate_json(s.model_dump_json()).value == v


def test_struct_value_is_a_plain_dict():
    s = _state(ParameterDataType.struct, value={"a": 1, "b": [2, 3]})
    assert s.value == {"a": 1, "b": [2, 3]}
    assert ParameterState.model_validate_json(s.model_dump_json()).value == {"a": 1, "b": [2, 3]}


def test_value_valid_values_and_default_share_one_type():
    # An int parameter: int value, int valid_values keys, int default_value — all V=int.
    s = _state(ParameterDataType.enum, value=0, valid_values={0: "off", 4: "on"}, default_value={0, 4})
    assert (s.value, s.valid_values, s.default_value) == (0, {0: "off", 4: "on"}, {0, 4})

    rt = ParameterState.model_validate_json(s.model_dump_json())
    assert rt.default_value == {0, 4}  # a set survives the JSON-array round-trip
    assert rt.valid_values == {0: "off", 4: "on"}  # int keys survive


def test_single_default_value_stays_scalar():
    s = _state(ParameterDataType.integer, default_value=5)
    assert s.default_value == 5  # a lone value is the scalar branch of `set[V] | V`, not a set


def test_a_parameter_compares_with_other_values_without_raising():
    """Its equality is by id among parameters; anything else (a stored raw value, as an ORM compares it) is unequal."""
    parameter = _state(ParameterDataType.integer, value=7)

    assert parameter == parameter.model_copy(update={"value": 8})
    assert parameter != 7


def test_a_discovery_suggests_rooms_and_older_ones_still_load():
    discovery = Discovery(
        id=uuid4(),
        integration="test",
        expected_credentials_options=[],
        transport="tcp",
        device_manufacturer=None,
        device_name="Fireplace",
        device_category="light",
        device_icon="mdi:fireplace",
        suggested_rooms=["Bathroom", "Kitchen"],
    )
    assert Discovery.model_validate_json(discovery.model_dump_json()) == discovery
    older = discovery.model_dump(mode="json", exclude={"suggested_rooms"})
    assert Discovery.model_validate(older).suggested_rooms == []


def test_the_device_categories():
    assert [category.value for category in DeviceCategory] == [
        "light",
        "climate",
        "multimedia",
        "security",
        "sensors",
        "fire_protection",
        "leak_protection",
        "other",
    ]


@pytest.mark.parametrize("category", [*DeviceCategory, None])
def test_a_category_is_a_plain_string_in_json(category: DeviceCategory | None):
    state = make_device_state()
    state.category = category
    assert state.model_dump(mode="json")["category"] == (category.value if category else None)
    assert DeviceState.model_validate_json(state.model_dump_json()).category is category


@pytest.mark.parametrize("stored", ["10", 10, "257", "Door Lock", "", "None"])
def test_a_category_stored_before_the_enum_reads_as_unknown(stored: str | int):
    record = make_device_state().model_dump(mode="json") | {"category": stored}
    assert DeviceState.model_validate(record).category is None
    patch = {"name": "Lock", "room_id": str(uuid4()), "category": stored}
    assert DevicePatch.model_validate(patch).category is None


@pytest.mark.parametrize("sent", ["10", 10, "Lightbulb"])
def test_a_discovery_of_an_older_integration_has_no_category(sent: str | int):
    discovery = {
        "id": uuid4(),
        "integration": "test",
        "expected_credentials_options": [],
        "transport": "tcp",
        "device_manufacturer": None,
        "device_name": "Lock",
        "device_category": sent,
        "device_icon": None,
    }
    assert Discovery.model_validate(discovery).device_category is None


@pytest.mark.parametrize(
    "found, main",
    [
        ([], None),
        (["other"], "other"),
        (["other", "climate", "sensors"], "climate"),
        (["sensors", "climate"], "sensors"),
        (["light", "leak_protection", "fire_protection"], "fire_protection"),
        (["light", "fire_protection", "security"], "security"),
    ],
)
def test_the_main_category_of_a_device_that_fits_several(found: list[str], main: str | None):
    assert DeviceCategory.main_of(DeviceCategory(category) for category in found) == main


def test_the_types_of_the_homes_things_tell_the_form_what_to_pick():
    class Entry(BaseModel):
        user: UserUUID | None = None

    class Settings(BaseModel):
        device: DeviceUUID
        rooms: list[RoomUUID] = []
        entries: list[Entry] = []

    schema = Settings.model_json_schema()
    assert schema["properties"]["device"]["picker"] == "device"
    assert schema["properties"]["rooms"]["items"]["picker"] == "room"
    assert schema["$defs"]["Entry"]["properties"]["user"]["anyOf"][0]["picker"] == "person"
    device = uuid4()
    assert Settings.model_validate({"device": str(device)}).device == device
