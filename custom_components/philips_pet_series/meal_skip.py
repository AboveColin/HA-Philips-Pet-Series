"""Decisions for changing one occurrence of a scheduled meal.

The schedule stays on the feeder. To skip a meal once, the integration switches
the meal off and switches it on again after its time. To serve less once, it
lowers the portion count and puts the old count back. A change that stays by
mistake means an animal without enough food, so every decision here prefers the
full meal when the situation is unclear. skip_manager.py carries the decisions out.

This file imports nothing from Home Assistant, so the tests load it alone.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta
from typing import Any

# A meal that starts sooner than this cannot be skipped, because the feeder
# needs time to fetch the changed schedule. A PAW5320 still took over a change
# made 60 seconds before the meal.
MIN_LEAD = timedelta(minutes=1)

# No more attempts to skip a meal this close to its time. A late one could look
# successful while the feeder serves the meal anyway.
LAST_CALL = timedelta(seconds=30)

# How long after its time a skipped meal is switched on again. The wait keeps a
# feeder whose clock runs late from serving the meal after all.
RESTORE_DELAY = timedelta(minutes=5)

# Wait between two attempts to switch a meal on again. There is no last attempt.
RETRY_INTERVAL = timedelta(minutes=5)

# Failed attempts before the user is told.
ALERT_AFTER = 3

# A second press on "feed ahead" or "manually fed" within this time is refused.
# It would take the meal after next, and "feed ahead" would feed twice.
PRESS_COOLDOWN_SECONDS = 60


@dataclass
class Skip:
    """A meal that this integration has changed for one occurrence, or is about to."""

    meal_id: str
    home_id: str
    device_id: str
    # "HH:MM" in local time, only for messages.
    label: str
    # The occurrence that is skipped.
    skip_at: datetime
    # From this moment on the meal belongs switched on.
    due_at: datetime
    failures: int = 0
    next_try: datetime | None = None
    # Whether the meal is switched off. If not, only its portions are lowered.
    off: bool = True
    # The portion count to put back, and every lower count that was written. All
    # of them are kept, because after a crash any one can be on the server.
    original: int | None = None
    lowered: list[int] = field(default_factory=list)

    @property
    def portions(self) -> int | None:
        """Return the lowered portion count, or None if it was not changed."""
        return self.lowered[-1] if self.lowered else None

    def describe(self) -> str:
        """Return the meal and what is different about it."""
        if self.off or self.portions is None:
            return self.label
        return f"{self.label} ({self.portions} instead of {self.original} portions)"

    def matches(self, enabled: bool, amount: int | None) -> bool:
        """Return whether a meal on the server is in the state of this skip."""
        return not enabled if self.off else amount == self.portions

    def is_upcoming(self, now: datetime) -> bool:
        """Return whether the changed occurrence is still ahead."""
        return self.is_active(now) and self.skip_at > now

    def is_due(self, now: datetime) -> bool:
        """Return whether an attempt to switch the meal on is wanted now."""
        return now >= self.due_at and (self.next_try is None or now >= self.next_try)

    def is_active(self, now: datetime) -> bool:
        """Return whether the meal is meant to be off now."""
        return now < self.due_at

    def keep_until_served(self) -> None:
        """Keep the meal off until its time has passed."""
        self.due_at = self.skip_at + RESTORE_DELAY

    def end(self, now: datetime) -> None:
        """Want the meal switched on from now on."""
        self.due_at = min(self.due_at, now)
        self.next_try = None

    def record_failure(self, now: datetime) -> None:
        """Note a failed attempt and plan the next one."""
        self.failures += 1
        self.next_try = now + RETRY_INTERVAL

    @property
    def needs_alert(self) -> bool:
        """Return whether the user has to know that the meal is still off."""
        return self.failures >= ALERT_AFTER


def too_late(skip_at: datetime, now: datetime) -> bool:
    """Return whether a meal starts too soon to be skipped reliably."""
    return skip_at - now < MIN_LEAD


def suspects(
    skips: Iterable[Skip],
    polled: Mapping[str, tuple[bool, int | None]],
    complete: bool,
    now: datetime,
) -> list[Skip]:
    """Return the skips that the polled meal list contradicts.

    polled maps the meal ids to (enabled, portions). A meal in another state was
    changed in the app, or the poll is older than the skip. A missing meal was
    deleted, but only a complete list can say so. Either way the caller has to
    ask the server again before it acts.
    """
    return [
        skip
        for skip in skips
        if skip.is_active(now)
        and (
            not skip.matches(*polled[skip.meal_id])
            if skip.meal_id in polled
            else complete
        )
    ]


def dump(skips: Iterable[Skip]) -> list[dict[str, Any]]:
    """Return the skips as JSON data."""
    records = []
    for skip in skips:
        record = asdict(skip)
        for key in ("skip_at", "due_at", "next_try"):
            record[key] = record[key].isoformat() if record[key] else None
        records.append(record)
    return records


def load(records: Any) -> tuple[list[Skip], list[Any]]:
    """Return (skips, unreadable records) from JSON data.

    The caller must report unreadable records: each one can be a meal that is
    still switched off.
    """
    skips: list[Skip] = []
    unreadable: list[Any] = []
    for record in records if isinstance(records, list) else []:
        try:
            next_try = record.get("next_try")
            skip = Skip(
                meal_id=str(record["meal_id"]),
                home_id=str(record["home_id"]),
                device_id=str(record["device_id"]),
                label=str(record.get("label", "?")),
                skip_at=datetime.fromisoformat(record["skip_at"]),
                due_at=datetime.fromisoformat(record["due_at"]),
                failures=int(record.get("failures", 0)),
                next_try=datetime.fromisoformat(next_try) if next_try else None,
                off=bool(record.get("off", True)),
                original=record.get("original"),
                lowered=[int(amount) for amount in record.get("lowered", [])],
            )
            if skip.lowered and portions(skip.original) is None:
                raise ValueError("no portion count to put back")
            if skip.skip_at.tzinfo is None or skip.due_at.tzinfo is None:
                raise ValueError("time without offset")
        except (AttributeError, KeyError, TypeError, ValueError):
            unreadable.append(record)
        else:
            skips.append(skip)
    return skips, unreadable


def portions(amount: Any) -> int | None:
    """Return a portion count, or None if it is not a whole number above zero."""
    try:
        value = float(amount)
    except (TypeError, ValueError):
        return None
    return int(value) if value.is_integer() and value >= 1 else None
