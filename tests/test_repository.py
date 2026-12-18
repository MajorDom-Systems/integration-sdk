"""Both first-class repositories must satisfy the same protocol behaviour."""

import sqlite3
from uuid import uuid4

import pytest
from factories import make_device_state

from majordom_integration_sdk.repository import (
    DeviceRepositoryMemory,
    DeviceRepositoryProtocol,
    SqliteDeviceRepository,
)
from majordom_integration_sdk.schemas.base import Base
from majordom_integration_sdk.schemas.device import Device, DeviceState, ProductIdentity
from majordom_integration_sdk.schemas.parameter import ParameterVisibility


class _PairingData(Base):
    """An integration's own typed `integration_data` (e.g. HomeKit pairing data)."""

    token: str


class _Endpoint(Base):
    """A parameter's own typed `integration_data`."""

    endpoint: int


class _Learned(Base):
    """Typed `integration_data` an unpaired device can hold: every field has a default."""

    firmware: str | None = None


class _MyDevice(Device[_PairingData]):
    pass


def make_my_device(
    device_id=None, token: str = "secret", integration: str | None = "example", physical_id=None
) -> _MyDevice:
    return _MyDevice(
        id=device_id or uuid4(),
        physical_id=physical_id or uuid4(),
        name="Lamp",
        room_id=uuid4(),
        transport="wifi",
        integration=integration,
        manufacturer="ACME",
        integration_data=_PairingData(token=token),
    )


@pytest.fixture(params=["memory", "sqlite"])
def repository(request, tmp_path) -> DeviceRepositoryProtocol:
    if request.param == "memory":
        return DeviceRepositoryMemory()
    return SqliteDeviceRepository(tmp_path / "devices.db")


async def test_save_and_read_back(repository, device_state):
    async with repository.session() as repo:
        await repo.save(device_state)

        state = await repo.state(physical_id=device_state.physical_id)
        got = await repo.get(physical_id=device_state.physical_id)
        assert state is not None and state.id == device_state.id
        assert got is not None and got.id == device_state.id
        assert [d.id for d in await repo.get_all()] == [device_state.id]


async def test_product_identity_round_trips(repository, device_state):
    device_state.product = ProductIdentity(namespace="zigbee", model="lumi.sensor_magnet.aq2", manufacturer="LUMI")
    async with repository.session() as repo:
        await repo.save(device_state)

        got = await repo.get(physical_id=device_state.physical_id)
        assert got is not None and got.product == device_state.product


async def test_get_unknown_is_none(repository):
    async with repository.session() as repo:
        assert await repo.state(physical_id=uuid4()) is None
        assert await repo.get(physical_id=uuid4()) is None


async def test_parameter_state_round_trip(repository, device_state):
    parameter = device_state.parameters[0]
    async with repository.session() as repo:
        await repo.save(device_state)

        fetched = await repo.get_parameter_state(physical_id=device_state.physical_id, parameter_id=parameter.id)
        assert fetched is not None and fetched.id == parameter.id

        parameter.value = 7
        await repo.save_parameter_state(physical_id=device_state.physical_id, parameter_state=parameter)
        updated = await repo.get_parameter_state(physical_id=device_state.physical_id, parameter_id=parameter.id)
        assert updated is not None and updated.value == 7


async def test_update_visibility(repository, device_state):
    parameter = device_state.parameters[0]
    async with repository.session() as repo:
        await repo.save(device_state)
        await repo.update_parameter_visibility(parameter.id, ParameterVisibility.system)
        fetched = await repo.get_parameter_state(physical_id=device_state.physical_id, parameter_id=parameter.id)
        assert fetched is not None and fetched.visibility is ParameterVisibility.system


async def test_reads_are_keyed_by_physical_id(repository, device_state):
    async with repository.session() as repo:
        await repo.save(device_state)
        assert await repo.get(physical_id=device_state.id) is None
        assert await repo.state(physical_id=device_state.id) is None


async def test_a_physical_id_held_by_another_record_is_refused(repository, device_state):
    other = make_device_state(physical_id=device_state.physical_id)
    async with repository.session() as repo:
        await repo.save(device_state)
        with pytest.raises((ValueError, sqlite3.IntegrityError)):
            await repo.save(other)


async def test_a_new_physical_id_updates_the_same_record(repository, device_state):
    """Pairing onto a kept record: its Hub id stays, its physical id moves."""
    async with repository.session() as repo:
        await repo.save(device_state)
        moved = device_state.model_copy(update={"physical_id": uuid4()})
        await repo.save(moved)
        assert await repo.state(physical_id=device_state.physical_id) is None
        state = await repo.state(physical_id=moved.physical_id)
        assert state is not None and state.id == device_state.id
        assert [d.id for d in await repo.get_all()] == [device_state.id]


async def test_delete(repository, device_state):
    async with repository.session() as repo:
        await repo.save(device_state)
        await repo.delete(device_state.id)
        assert await repo.state(physical_id=device_state.physical_id) is None


async def test_typed_read_returns_typed_integration_data(repository):
    device = make_my_device(token="secret")
    async with repository.session() as repo:
        await repo.save(device)

        got = await repo.get(physical_id=device.physical_id, as_=_MyDevice)
        assert got is not None
        assert isinstance(got.integration_data, _PairingData)
        assert got.integration_data.token == "secret"

        listed = await repo.get_all(as_=_MyDevice)
        assert [d.integration_data.token for d in listed] == ["secret"]


async def test_a_typed_state_reads_the_data_of_the_device_and_its_parameters(repository, device_state):
    device_state.parameters[0].integration_data = {"endpoint": 1}
    async with repository.session() as repo:
        await repo.save(device_state)
        await repo.save(
            make_my_device(
                device_id=device_state.id, physical_id=device_state.physical_id, integration=device_state.integration
            )
        )

        state = await repo.state(physical_id=device_state.physical_id, as_=DeviceState[_PairingData, _Endpoint])
        assert state is not None and state.integration_data.token == "secret"
        assert state.parameters[0].integration_data.endpoint == 1
        untyped = await repo.state(physical_id=device_state.physical_id)  # a bare name means any data
        assert untyped is not None and untyped.parameters[0].integration_data == {"endpoint": 1}


async def test_device_and_state_views_merge(repository, device_state):
    """Device carries integration_data, DeviceState parameters too — saving one must not clobber the other's half of
    the record, nor a DeviceState that wasn't given integration_data the stored one."""
    device = make_my_device(
        device_id=device_state.id, physical_id=device_state.physical_id, token="t", integration=device_state.integration
    )
    async with repository.session() as repo:
        await repo.save(device_state)  # info + parameters
        await repo.save(device)  # info + integration_data

        state = await repo.state(physical_id=device_state.physical_id)
        typed = await repo.get(physical_id=device_state.physical_id, as_=_MyDevice)
        assert state is not None and len(state.parameters) == 1, "parameters must survive a Device save"
        assert typed is not None and typed.integration_data.token == "t"

        # ...and the reverse order.
        await repo.save(device_state)
        typed_again = await repo.get(physical_id=device_state.physical_id, as_=_MyDevice)
        assert typed_again is not None, "integration_data must survive a DeviceState save"
        assert typed_again.integration_data.token == "t"


async def test_a_typed_state_without_data_holds_its_own_model_and_keeps_the_stored_one(repository, device_state):
    """Built without `integration_data`, a typed device holds its own model validated from `{}`; the field stays unset,
    so saving it leaves the stored data as it is."""
    state = DeviceState[_Learned](**device_state.model_dump(exclude={"integration_data"}))
    assert isinstance(state.integration_data, _Learned)
    async with repository.session() as repo:
        await repo.save(make_my_device(device_id=state.id, token="t", integration=state.integration))
        await repo.save(state)

        typed = await repo.get(physical_id=state.physical_id, as_=_MyDevice)
        assert typed is not None and typed.integration_data.token == "t"


async def test_data_filled_in_place_on_a_device_saved_without_any_is_kept(repository):
    """Read back from a record without data, a typed device holds its own model, unset; filled in place (a pairing on
    the record the Hub seeded), it is saved: the record has no data to keep."""
    seeded = Device(
        id=uuid4(), physical_id=uuid4(), name="Lamp", room_id=uuid4(), transport="wifi", integration="example",
        manufacturer=None,
    )  # fmt: skip
    async with repository.session() as repo:
        await repo.save(seeded)
        device = await repo.get(physical_id=seeded.physical_id, as_=Device[_Learned])
        assert device is not None
        device.integration_data.firmware = "1.2"
        await repo.save(device)

        kept = await repo.get(physical_id=seeded.physical_id, as_=Device[_Learned])
        assert kept is not None and kept.integration_data.firmware == "1.2"


@pytest.mark.parametrize("stored", [{}, None])
async def test_data_filled_in_place_on_a_state_saved_onto_a_record_holding_none_is_kept(repository, stored):
    """The `{}` (or null) the Hub stores a device with before pairing is no data to keep: a typed state built without
    any and filled in place (a pairing) is saved, as the Hub's own repository does."""
    seeded = Device(
        id=uuid4(), physical_id=uuid4(), name="Lamp", room_id=uuid4(), transport="wifi", integration="example",
        manufacturer=None, integration_data=stored,
    )  # fmt: skip
    async with repository.session() as repo:
        await repo.save(seeded)
        state = DeviceState[_Learned](**seeded.model_dump(exclude={"integration_data"}), parameters=[])
        state.integration_data.firmware = "1.2"
        await repo.save(state)

        kept = await repo.get(physical_id=seeded.physical_id, as_=Device[_Learned])
        assert kept is not None and kept.integration_data.firmware == "1.2"


def test_optional_data_is_none_until_paired(device_state):
    """`Device[X | None]`: unset, or the `{}` the Hub stores a device with before pairing, is None."""
    optional = DeviceState[_PairingData | None]
    assert optional(**device_state.model_dump(exclude={"integration_data"})).integration_data is None
    assert optional(**device_state.model_dump()).integration_data is None


@pytest.fixture(params=["memory", "sqlite"])
def make_scoped(request, tmp_path):
    """Factory building repositories that share one backing store, scoped per call."""
    store: dict = {}
    path = tmp_path / "scoped.db"

    def make(integration):
        if request.param == "memory":
            return DeviceRepositoryMemory(integration=integration, store=store)
        return SqliteDeviceRepository(path, integration=integration)

    return make


async def test_scope_limits_get_all(make_scoped):
    admin = make_scoped(None)  # full access
    async with admin.session() as repo:
        await repo.save(make_device_state(integration="mine"))
        await repo.save(make_device_state(integration="other"))

    async with make_scoped("mine").session() as repo:
        assert {d.integration for d in await repo.get_all()} == {"mine"}
    async with make_scoped(None).session() as repo:
        assert {d.integration for d in await repo.get_all()} == {"mine", "other"}


async def test_scope_rejects_foreign_save(make_scoped):
    async with make_scoped("mine").session() as repo:
        with pytest.raises(PermissionError):
            await repo.save(make_device_state(integration="other"))


async def test_scope_hides_foreign_reads(make_scoped):
    foreign = make_device_state(integration="other")
    async with make_scoped(None).session() as repo:
        await repo.save(foreign)
    async with make_scoped("mine").session() as repo:
        assert await repo.state(physical_id=foreign.physical_id) is None
        assert await repo.get(physical_id=foreign.physical_id) is None
        assert (
            await repo.get_parameter_state(physical_id=foreign.physical_id, parameter_id=foreign.parameters[0].id)
            is None
        )


async def test_sqlite_persists_across_sessions(tmp_path, device_state):
    repo = SqliteDeviceRepository(tmp_path / "devices.db")
    async with repo.session() as session:
        await session.save(device_state)
    # A brand-new repository object over the same file still sees the device.
    reopened = SqliteDeviceRepository(tmp_path / "devices.db")
    async with reopened.session() as session:
        persisted = await session.state(physical_id=device_state.physical_id)
        assert persisted is not None and persisted.id == device_state.id


async def test_lookups_are_keyword_only(repository, device_state):
    async with repository.session() as repo:
        with pytest.raises(TypeError):
            await repo.get(device_state.physical_id)
