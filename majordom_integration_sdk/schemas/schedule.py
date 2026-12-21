"""When something happens, as cron says it: each field the set of values it allows, as bits."""

from datetime import date, datetime, time, timedelta
from typing import Any

from pydantic import Field

from .base import Base
from .parameter import Parameter, ParameterUnit

LAST_DAY = 31  # the bit of `days` that means the month's last day, whatever its length
_SEARCH_DAYS = 28 * 366  # weekdays and February 29 repeat together every 28 years

# a `schedule` parameter's fields, found by their units
_FIELDS = {
    ParameterUnit.minute_set: "minutes",
    ParameterUnit.hour_set: "hours",
    ParameterUnit.day_set: "days",
    ParameterUnit.month_set: "months",
    ParameterUnit.weekday_set: "weekdays",
    ParameterUnit.second: "duration",
}


def bit_set(*values: int) -> int:
    """The bits of these values: `bit_set(0, 30)` is minutes 0 and 30, `bit_set(*range(5))` Monday to Friday."""
    bits = 0
    for value in values:
        bits |= 1 << value
    return bits


def _has(bits: int | None, value: int) -> bool:
    return bits is None or bool(bits >> value & 1)


class Schedule(Base):
    """Cron's five fields, each the set of values it allows as bits (see `ParameterUnit`); None allows any, 0 none.

    A minute matches when every field holds its part of it. Unlike cron, a day must be in both `days` and `weekdays`
    (cron takes either when both are set). With a `duration` each match opens a window that long (a night mode: 22:00
    for 9 hours), without one it is an instant (an alarm). Moments are compared by their wall-clock fields: pass
    local time.
    """

    minutes: int | None = Field(default=None, ge=0, lt=1 << 60)
    hours: int | None = Field(default=None, ge=0, lt=1 << 24)
    days: int | None = Field(default=None, ge=0, lt=1 << 32)
    months: int | None = Field(default=None, ge=0, lt=1 << 12)
    weekdays: int | None = Field(default=None, ge=0, lt=1 << 7)
    duration: int | None = Field(default=None, ge=0)  # seconds

    def matches_day(self, day: date) -> bool:
        is_last = (day + timedelta(days=1)).month != day.month
        in_days = _has(self.days, day.day - 1) or (is_last and _has(self.days, LAST_DAY))
        return in_days and _has(self.months, day.month - 1) and _has(self.weekdays, day.weekday())

    def matches(self, moment: datetime) -> bool:
        """A match starts in this moment's minute."""
        return self.matches_day(moment.date()) and _has(self.hours, moment.hour) and _has(self.minutes, moment.minute)

    def next_start(self, after: datetime) -> datetime | None:
        """The first match after this moment, in its time zone; None when none ever comes (February 30)."""
        start = after.replace(second=0, microsecond=0) + timedelta(minutes=1)
        for offset in range(_SEARCH_DAYS):
            day = start.date() + timedelta(days=offset)
            if not self.matches_day(day):
                continue
            for hour in range(start.hour if offset == 0 else 0, 24):
                if not _has(self.hours, hour):
                    continue
                first = start.minute if offset == 0 and hour == start.hour else 0
                minute = next((m for m in range(first, 60) if _has(self.minutes, m)), None)
                if minute is not None:
                    return datetime.combine(day, time(hour, minute), tzinfo=after.tzinfo)
        return None

    def is_active(self, moment: datetime) -> bool:
        """In a window opened at most `duration` ago; a schedule without one is active in its matching minutes."""
        if not self.duration:
            return self.matches(moment)
        start = self.next_start(moment - timedelta(seconds=self.duration))
        return start is not None and start <= moment

    @classmethod
    def from_value(cls, parameter: Parameter, value: dict[str, Any]) -> "Schedule":
        """From a `schedule` parameter's struct value (field id -> value)."""
        fields = {_FIELDS[field.unit]: value.get(str(field.id)) for field in _fields(parameter)}
        return cls(**fields)

    def to_value(self, parameter: Parameter) -> dict[str, Any]:
        """As a `schedule` parameter's struct value (field id -> value)."""
        return {str(field.id): getattr(self, _FIELDS[field.unit]) for field in _fields(parameter)}


def _fields(parameter: Parameter) -> list[Parameter]:
    return [field for field in parameter.fields or [] if field.unit in _FIELDS]
