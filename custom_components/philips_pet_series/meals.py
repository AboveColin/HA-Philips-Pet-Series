"""Expanding a feeder's meal schedule into concrete occurrences.

Philips describes meals as a time plus the weekdays they repeat on, so turning
that into actual datetimes is shared by the meal calendar and the "next meal"
sensor.
"""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import logging

from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

# How long a feeding is treated as "happening" — only used to give calendar
# entries a visible duration.
MEAL_DURATION = timedelta(minutes=10)


@dataclass(frozen=True)
class MealOccurrence:
    """A single scheduled feeding at a concrete moment."""

    start: datetime
    end: datetime
    name: str
    portions: object
    feed_time: str
    meal_id: str = ""


def device_meals(coordinator, device_id) -> list:
    """Return the enabled meals belonging to one device."""
    meals = []
    for meal in coordinator.data.get("meals", []):
        if not getattr(meal, "enabled", False):
            continue
        if str(getattr(meal, "device_id", "")) != str(device_id):
            continue
        meals.append(meal)
    return meals


def _parse_feed_time(meal):
    """Return (time, is_utc) for a meal's feed time, or None if unparseable.

    A trailing "Z" means the API already reported UTC; without it the time is
    local to the account.
    """
    feed_time = getattr(meal, "feed_time", "") or ""
    try:
        if feed_time.endswith("Z"):
            return datetime.strptime(feed_time, "%H:%MZ").time(), True
        return datetime.strptime(feed_time, "%H:%M").time(), False
    except ValueError:
        _LOGGER.error(
            "Invalid feed_time for meal '%s': %r does not match HH:MM or HH:MMZ",
            getattr(meal, "name", "?"),
            feed_time,
        )
        return None


def occurrences(coordinator, device_id, start: datetime, end: datetime) -> list[MealOccurrence]:
    """Expand a device's meals into every occurrence between start and end."""
    return _expand(device_meals(coordinator, device_id), start, end)


def _expand(meals, start: datetime, end: datetime) -> list[MealOccurrence]:
    """Expand meals into every occurrence between start and end."""
    result: list[MealOccurrence] = []
    for meal in meals:
        parsed = _parse_feed_time(meal)
        if parsed is None:
            continue
        feed_time, is_utc = parsed
        # Philips numbers weekdays 1=Monday..7=Sunday; Python uses 0=Monday.
        repeat_days = {
            day - 1 for day in getattr(meal, "repeat_days", []) or [] if 1 <= day <= 7
        }
        if not repeat_days:
            continue
        current = start.date()
        # Step back a day so an occurrence that started just before the window
        # but is still running is not missed.
        current -= timedelta(days=1)
        while current <= end.date():
            if current.weekday() in repeat_days:
                naive = datetime.combine(current, feed_time)
                if is_utc:
                    begin = naive.replace(tzinfo=timezone.utc)
                else:
                    begin = dt_util.as_utc(naive)
                finish = begin + MEAL_DURATION
                if finish >= start and begin <= end:
                    result.append(
                        MealOccurrence(
                            start=begin,
                            end=finish,
                            name=getattr(meal, "name", "Meal"),
                            portions=getattr(meal, "portion_amount", None),
                            feed_time=getattr(meal, "feed_time", ""),
                            meal_id=str(getattr(meal, "id", "")),
                        )
                    )
            current += timedelta(days=1)
    result.sort(key=lambda occurrence: occurrence.start)
    return result


def next_occurrence(coordinator, device_id, now: datetime | None = None):
    """Return the next meal that has not started yet, if any.

    Strictly upcoming: a meal currently being served is in the past as far as
    "next meal" is concerned, and reporting it would render as a time that has
    already passed.  The calendar, which does need the in-progress one, uses
    ``occurrences`` directly.
    """
    now = now or dt_util.now()
    for occurrence in occurrences(coordinator, device_id, now, now + timedelta(days=8)):
        if occurrence.start > now:
            return occurrence
    return None


def next_meal_start(meal, now: datetime | None = None) -> datetime | None:
    """Return when one meal is next due, whether it is switched on or not."""
    now = now or dt_util.now()
    return next(
        (o.start for o in _expand([meal], now, now + timedelta(days=8)) if o.start > now),
        None,
    )
