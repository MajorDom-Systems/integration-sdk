from datetime import datetime
from uuid import uuid4
from zoneinfo import ZoneInfo

import pytest

from majordom_integration_sdk.schemas import LAST_DAY, Schedule, bit_set
from majordom_integration_sdk.schemas.parameter import (
    Parameter,
    ParameterDataType,
    ParameterRole,
    ParameterUnit,
    ParameterVisibility,
)

# */15 9-17 * * 1-5: every quarter hour of the working day
WORKING_HOURS = Schedule(minutes=bit_set(0, 15, 30, 45), hours=bit_set(*range(9, 18)), weekdays=bit_set(*range(5)))
# 22:00 for 9 hours, every night
NIGHT = Schedule(minutes=bit_set(0), hours=bit_set(22), duration=9 * 3600)


@pytest.mark.parametrize(
    ("after", "start"),
    [
        (datetime(2026, 12, 22, 10, 7), datetime(2026, 12, 22, 10, 15)),  # Tuesday
        (datetime(2026, 12, 22, 10, 15), datetime(2026, 12, 22, 10, 30)),  # strictly after
        (datetime(2026, 12, 25, 17, 50), datetime(2026, 12, 28, 9, 0)),  # Friday evening -> Monday morning
    ],
)
def test_the_next_start_follows_every_field(after: datetime, start: datetime):
    assert WORKING_HOURS.next_start(after) == start


def test_the_last_day_of_the_month_is_whatever_its_length():
    month_end = Schedule(minutes=bit_set(0), hours=bit_set(0), days=bit_set(LAST_DAY))

    assert month_end.next_start(datetime(2028, 2, 10)) == datetime(2028, 2, 29)
    assert month_end.next_start(datetime(2028, 2, 29)) == datetime(2028, 3, 31)


def test_a_day_must_be_in_both_the_days_and_the_weekdays():
    friday_13th = Schedule(minutes=bit_set(0), hours=bit_set(12), days=bit_set(12), weekdays=bit_set(4))

    assert friday_13th.next_start(datetime(2026, 12, 21)) == datetime(2027, 8, 13, 12, 0)


def test_a_schedule_that_never_comes_has_no_start():
    assert Schedule(days=bit_set(29), months=bit_set(1)).next_start(datetime(2026, 1, 1)) is None  # February 30
    assert Schedule(minutes=0).next_start(datetime(2026, 1, 1)) is None


def test_a_rare_day_is_found_years_ahead():
    leap_monday = Schedule(
        minutes=bit_set(0), hours=bit_set(0), days=bit_set(28), months=bit_set(1), weekdays=bit_set(0)
    )

    assert leap_monday.next_start(datetime(2026, 1, 1)) == datetime(2044, 2, 29)


@pytest.mark.parametrize(
    ("moment", "active"),
    [
        (datetime(2026, 12, 21, 21, 59), False),
        (datetime(2026, 12, 21, 22, 0), True),
        (datetime(2026, 12, 22, 6, 59), True),  # across midnight
        (datetime(2026, 12, 22, 7, 0), False),
    ],
)
def test_a_duration_makes_each_start_a_window(moment: datetime, active: bool):
    assert NIGHT.is_active(moment) is active


def test_an_instant_is_active_in_its_minute_only():
    alarm = Schedule(minutes=bit_set(30), hours=bit_set(7))

    assert alarm.is_active(datetime(2026, 12, 22, 7, 30, 59))
    assert not alarm.is_active(datetime(2026, 12, 22, 7, 31))


def test_the_start_keeps_the_moments_time_zone():
    berlin = ZoneInfo("Europe/Berlin")

    assert NIGHT.next_start(datetime(2027, 3, 27, 23, 0, tzinfo=berlin)) == datetime(2027, 3, 28, 22, 0, tzinfo=berlin)


def test_a_bit_beyond_its_field_is_refused():
    with pytest.raises(ValueError):
        Schedule(hours=1 << 24)


def _field(unit: ParameterUnit) -> Parameter:
    return Parameter(
        id=uuid4(),
        name=unit.value,
        data_type=ParameterDataType.integer,
        unit=unit,
        role=ParameterRole.control,
        visibility=ParameterVisibility.user,
        integration_data=None,
    )


def test_a_schedule_parameter_carries_its_fields_by_unit():
    units = [ParameterUnit.minute_set, ParameterUnit.hour_set, ParameterUnit.weekday_set, ParameterUnit.second]
    parameter = Parameter(
        id=uuid4(),
        name="Night mode",
        data_type=ParameterDataType.struct,
        unit=ParameterUnit.schedule,
        role=ParameterRole.control,
        visibility=ParameterVisibility.user,
        fields=[_field(unit) for unit in units],
        integration_data=None,
    )
    schedule = Schedule(minutes=bit_set(0), hours=bit_set(22), weekdays=bit_set(5, 6), duration=3600)

    value = schedule.to_value(parameter)

    assert len(value) == 4  # the device has no days or months fields: they allow any
    assert Schedule.from_value(parameter, value) == schedule
