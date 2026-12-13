"""Change single meals of the schedule that is stored on the feeder.

One manager per config entry. It switches a meal off or lowers its portions in
the Philips cloud, remembers that on disk, and undoes it after the meal. The
switches, buttons and the problem sensor only call it, so there is one place
that changes the schedule.

Two rules hold in every path:

- The intention is saved before the cloud call. After a crash or a restart the
  manager still knows which meals it owes the feeder.
- A change counts only when the meal list, read again from the server, shows it.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Iterable
from dataclasses import replace
from datetime import datetime, timedelta
import json
import logging
import time
from typing import Any

import aiohttp

from homeassistant.components import persistent_notification
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import issue_registry as ir
from homeassistant.helpers.event import async_track_time_interval
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

from petsseries import PetsSeriesClient

from . import meal_skip
from .const import (
    CONF_ACCESS_TOKEN,
    CONF_DEDUCT_BEYOND_NEXT,
    CONF_DEDUCT_DISPENSED,
    CONF_ID_TOKEN,
    CONF_REFRESH_TOKEN,
    DEDUCT_BEYOND_NEXT_DEFAULT,
    DEDUCT_DISPENSED_DEFAULT,
    DOMAIN,
)
from .datapoints import feed_dp_id
from .meal_skip import Skip
from .meals import next_meal_start, next_occurrence

_LOGGER = logging.getLogger(__name__)

TICK = timedelta(minutes=1)
ATTEMPTS = 3
ATTEMPT_PAUSE = 2
# Per request. An attempt is a write and a read.
REQUEST_TIMEOUT = 10
FEED_TIMEOUT = 30


class MealGone(Exception):
    """The server no longer lists the meal."""


class FeedRefused(Exception):
    """The feed command was certainly not carried out."""


def _store(hass: HomeAssistant, entry_id: str) -> Store:
    return Store(hass, 1, f"{DOMAIN}.meal_skips.{entry_id}")


def _issue_id(entry_id: str) -> str:
    return f"meal_still_off_{entry_id}"


def _reason(err: BaseException | None) -> str:
    """Return an error as text. A timeout has no message of its own."""
    return str(err) or type(err).__name__


async def async_set_enabled(
    client: PetsSeriesClient, home, meal_id: str, enabled: bool, attempts: int = ATTEMPTS
) -> None:
    """Switch a meal and confirm it with the meal list of the server.

    The list decides, not the answer to the write: a write that timed out can
    still have worked, and an accepted one can have had no effect.

    Raises MealGone, or HomeAssistantError when the state is not confirmed.
    """
    error: BaseException | None = None
    for attempt in range(1, attempts + 1):
        if attempt > 1:
            await asyncio.sleep(ATTEMPT_PAUSE)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                await client.meals.set_meal_enabled(home, meal_id, enabled)
        except Exception as err:  # noqa: BLE001 - the list below decides
            error = err
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                meals = await client.meals.get_meals(home)
        except Exception as err:  # noqa: BLE001 - try again
            error = err
            continue
        meal = next((m for m in meals if str(m.id) == meal_id), None)
        if meal is None:
            raise MealGone
        if bool(meal.enabled) is enabled:
            return
        error = error or HomeAssistantError("the server did not take over the change")
    raise HomeAssistantError(_reason(error))


async def async_set_portions(
    client: PetsSeriesClient,
    home,
    meal_id: str,
    amount: int,
    attempts: int = ATTEMPTS,
    only_from: Iterable[int] | None = None,
) -> int | None:
    """Set the portions of a meal. Return the count that the server has then.

    With only_from, a meal with any other count stays as it is: the user has
    changed it in the app.

    Raises MealGone, or HomeAssistantError when the state is not confirmed.
    """
    error: BaseException | None = None
    # One read more than writes, because a read confirms the write before it.
    for attempt in range(attempts + 1):
        if attempt > 1:
            await asyncio.sleep(ATTEMPT_PAUSE)
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                meals = await client.meals.get_meals(home)
        except Exception as err:  # noqa: BLE001 - try again
            error = err
            continue
        meal = next((m for m in meals if str(m.id) == meal_id), None)
        if meal is None:
            raise MealGone
        current = meal_skip.portions(meal.portion_amount)
        if current == amount or (only_from is not None and current not in only_from):
            return current
        if not meal.repeat_days:
            # update_meal would turn "no weekday" into "every day".
            raise HomeAssistantError("the meal has no weekdays")
        if attempt == attempts:
            break
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                # This request carries the name, time and weekdays too. They come
                # from the read above, so a change made in the app stays.
                await client.meals.update_meal(home, replace(meal, portion_amount=amount))
        except Exception as err:  # noqa: BLE001 - the next read decides
            error = err
    raise HomeAssistantError(
        _reason(error) if error else "the server did not take over the change"
    )


async def async_undo(
    client: PetsSeriesClient, home, skip: Skip, attempts: int = ATTEMPTS
) -> int | None:
    """Put a meal back to normal. Return its portions if they were lowered.

    Switched on first: a meal with too little food is better than none.
    """
    if skip.off:
        await async_set_enabled(client, home, skip.meal_id, True, attempts)
        skip.off = False
    if not skip.lowered:
        return None
    return await async_set_portions(
        client, home, skip.meal_id, skip.original, attempts, only_from=skip.lowered
    )


class SkipManager:
    """Skips meals and makes sure that they come back."""

    def __init__(
        self, hass: HomeAssistant, entry: ConfigEntry, client: PetsSeriesClient, coordinator
    ) -> None:
        self._hass = hass
        self._entry = entry
        self._client = client
        self._coordinator = coordinator
        self._store = _store(hass, entry.entry_id)
        self._skips: dict[str, Skip] = {}
        # One change at a time. Two presses on a dashboard arrive in parallel.
        self._lock = asyncio.Lock()
        self._pressed_at: dict[str, float] = {}
        self._stopped = False

    # Life cycle

    async def async_start(self) -> None:
        """Load the open skips and start to watch them."""
        skips, unreadable = meal_skip.load(await self._store.async_load())
        self._skips = {skip.meal_id: skip for skip in skips}
        if unreadable:
            _LOGGER.error(
                "%d saved meal skips are unreadable. Check in the Philips app that "
                "all meals are switched on",
                len(unreadable),
            )
        self._publish()
        self._entry.async_on_unload(
            async_track_time_interval(self._hass, self._async_tick, TICK)
        )
        self._entry.async_on_unload(
            self._coordinator.async_add_listener(self._handle_poll)
        )
        # Meals that became due while Home Assistant was down do not wait for
        # the first tick.
        self._entry.async_create_background_task(
            self._hass, self._async_tick(), f"{DOMAIN} restore meals"
        )

    async def async_stop(self) -> None:
        """Stop, after the change that is running now has finished."""
        self._stopped = True
        async with self._lock:
            pass

    async def async_release(self) -> None:
        """Switch every skipped meal on, because nobody will do it later."""
        async with self._lock:
            now = dt_util.utcnow()
            for skip in list(self._skips.values()):
                skip.end(now)
                await self._restore(skip, ATTEMPTS)
            await self._save()
            _notify_left_off(self._hass, self._entry.entry_id, self._skips.values())

    # What the entities read

    def skip_for(self, meal_id: str) -> Skip | None:
        """Return the change of a meal, until the meal is confirmed back to normal."""
        return self._skips.get(meal_id)

    def alerts(self, device_id: str) -> list[Skip]:
        """Return the meals of a feeder that could not be put back to normal."""
        return [
            s for s in self._skips.values() if s.device_id == device_id and s.needs_alert
        ]

    # What the entities call

    async def async_skip(self, meal_id: str) -> None:
        """Skip the next occurrence of a meal."""
        async with self._lock:
            await self._skip(meal_id)

    async def async_unskip(self, meal_id: str) -> None:
        """Switch a skipped meal on again now."""
        async with self._lock:
            skip = self._skips.get(meal_id)
            if skip is None or not skip.off:
                return
            skip.end(dt_util.utcnow())
            await self._save()
            await self._restore_or_raise(skip)

    async def async_portion_given(self, device) -> None:
        """Take one portion off the next meal, because it was given already."""
        async with self._lock:
            skipped = self._skipped_before_next(device)
            if skipped is not None and not self._beyond_next():
                raise HomeAssistantError(
                    f"The next meal at {skipped.label} is already skipped, so nothing was "
                    "taken off. The options of the integration can allow the meal after it"
                )
            await self._take_off(device, 1)

    async def async_dispensed(self, device, count: int) -> None:
        """Take portions that were just dispensed off the next meal.

        What is more than the next meal has comes off the one after it, but only
        with the option for that. Otherwise it was extra food.

        Never raises. The food is out already, and an error would make the feed
        button look as if it had failed. The next press would feed twice.
        """
        if not self._entry.options.get(CONF_DEDUCT_DISPENSED, DEDUCT_DISPENSED_DEFAULT):
            return
        left = count
        try:
            async with self._lock:
                if self._upcoming(device) is None or (
                    self._skipped_before_next(device) is not None and not self._beyond_next()
                ):
                    return
                if await self._is_offline(device):
                    raise HomeAssistantError(
                        "the feeder is offline, so the food may not have come out"
                    )
                left -= await self._take_off(device, left)
                while left > 0 and self._beyond_next() and self._upcoming(device):
                    left -= await self._take_off(device, left)
        except Exception as err:  # noqa: BLE001 - see above
            _LOGGER.warning(
                "%d of %d dispensed portions were not taken off the meal plan: %s",
                left, count, _reason(err),
            )
            persistent_notification.async_create(
                self._hass,
                f"The feeder was told to dispense {count} portion(s), but {left} of them "
                f"were not taken off the meal plan: {_reason(err)}\n\n"
                "Do not press the feed button again for this. If the food is in the bowl, "
                'use "One portion given" to take it off by hand.',
                "Pet feeder: meal plan not adjusted",
                f"{DOMAIN}_not_deducted_{device.id}",
            )

    async def async_manual_fed(self, device) -> None:
        """Skip the next meal, because the animal was fed by hand."""
        async with self._lock:
            self._check_cooldown(device)
            await self._skip(self._next_meal(device).meal_id)
            self._pressed_at[str(device.id)] = time.monotonic()

    async def async_feed_ahead(self, device) -> None:
        """Serve the next meal now and skip it at its time.

        The meal is switched off first. The other order could feed twice: once
        now, and once more when the switch-off fails.
        """
        async with self._lock:
            self._check_cooldown(device)
            occurrence = self._next_meal(device)
            # The poll can be minutes old, and this count is what gets served.
            await self._read_meal(occurrence.meal_id)
            amount = self._planned_portions(occurrence.meal_id, dt_util.utcnow())
            if amount is None:
                raise HomeAssistantError(
                    f"Nothing was fed: the next meal has no usable portion count "
                    f"({occurrence.portions!r})"
                )
            await self._check_feeder_reachable(device)

            # Until the food is out, the saved skip says "switch on at once". If
            # Home Assistant stops in between, the meal is served at its time.
            skip = await self._skip(occurrence.meal_id, provisional=True)
            self._pressed_at[str(device.id)] = time.monotonic()
            try:
                await self._feed_once(device, amount)
            except FeedRefused as err:
                self._pressed_at.pop(str(device.id), None)
                outcome = await self._undo_now(skip, ATTEMPTS)
                raise HomeAssistantError(f"Nothing was fed: {err}. {outcome}") from err
            except Exception as err:  # noqa: BLE001 - the answer is missing
                _LOGGER.warning("No clear answer to the feed command: %s", _reason(err))
                outcome = await self._undo_now(skip, ATTEMPTS)
                message = (
                    f"The feeder did not confirm the command ({_reason(err)}), so it is "
                    f"unknown whether {amount} portions were served. {outcome} Check the "
                    'bowl: if the food is there, press "Skip next meal".'
                )
                persistent_notification.async_create(
                    self._hass, message, "Pet feeder: check the bowl",
                    f"{DOMAIN}_feed_unclear_{device.id}",
                )
                raise HomeAssistantError(message) from err
            skip.keep_until_served()
            await self._save()

    async def async_reset(self, home, device) -> None:
        """Put every meal back to normal and on, also those switched off in the app."""
        async with self._lock:
            now = dt_util.utcnow()
            mine = [s for s in self._skips.values() if s.device_id == str(device.id)]
            for skip in mine:
                skip.end(now)
            await self._save()
            try:
                async with asyncio.timeout(REQUEST_TIMEOUT):
                    meals = await self._client.meals.get_meals(home)
            except Exception as err:  # noqa: BLE001
                raise HomeAssistantError(
                    f"The meals could not be read: {_reason(err)}"
                ) from err
            failed = []
            for meal in meals:
                if str(meal.device_id) != str(device.id) or meal.enabled:
                    continue
                skip = self._skips.get(str(meal.id))
                if skip is not None and skip.off:
                    continue
                try:
                    await async_set_enabled(self._client, home, str(meal.id), True)
                except MealGone:
                    continue
                except HomeAssistantError as err:
                    failed.append(f"{_label(meal)} ({err})")
                else:
                    self._set_local(str(meal.id), enabled=True)
            for skip in mine:
                if not await self._restore(skip, ATTEMPTS):
                    failed.append(skip.describe())
            await self._save()
            if failed:
                raise HomeAssistantError(
                    f"These meals are not back to normal: {', '.join(failed)}"
                )

    # Changing one occurrence

    async def _take_off(self, device, count: int) -> int:
        """Take up to count portions off the next meal. Return how many it had."""
        meal_id = self._next_meal(device).meal_id
        # A count changed in the app since the last poll must not be lost.
        await self._read_meal(meal_id)
        now = dt_util.utcnow()
        planned = self._planned_portions(meal_id, now)
        if planned is None:
            raise HomeAssistantError("The next meal has no usable portion count")
        if planned <= count:
            await self._skip(meal_id)
            return planned
        skip = self._draft(meal_id, now)
        skip.off = False
        skip.original = skip.original or planned
        target = planned - count
        skip.lowered = [a for a in skip.lowered if a != target] + [target]
        await self._apply(
            skip, now, "changed",
            lambda home: async_set_portions(self._client, home, meal_id, target),
        )
        self._set_local(meal_id, portion_amount=target)
        self._publish()
        return count

    async def _skip(self, meal_id: str, provisional: bool = False) -> Skip:
        """Switch a meal off until its next occurrence has passed."""
        now = dt_util.utcnow()
        old = self._skips.get(meal_id)
        if old is not None and old.off and old.is_upcoming(now):
            return old
        skip = self._draft(meal_id, now)
        if provisional:
            skip.due_at = now
        await self._apply(
            skip, now, "skipped",
            lambda home: async_set_enabled(self._client, home, meal_id, False),
        )
        self._set_local(meal_id, enabled=False)
        self._publish()
        return skip

    def _draft(self, meal_id: str, now: datetime) -> Skip:
        """Return a skip of the next occurrence, or raise if it is impossible."""
        if self._stopped:
            raise HomeAssistantError("The integration is being reloaded. Try again")
        meal = self._meal(meal_id)
        home = None if meal is None else self._home_of(str(meal.device_id))
        if meal is None or home is None:
            raise HomeAssistantError("The meal is not in the current meal list")
        old = self._skips.get(meal_id)
        if not meal.enabled and (old is None or not old.off):
            raise HomeAssistantError(
                f"The meal at {_label(meal)} is already switched off in the Philips app"
            )
        skip_at = next_meal_start(meal)
        if skip_at is None:
            raise HomeAssistantError(f"The meal at {_label(meal)} has no next date")
        if meal_skip.too_late(skip_at, now):
            raise HomeAssistantError(
                f"The meal at {_label(meal)} starts in less than "
                f"{int(meal_skip.MIN_LEAD.total_seconds())} seconds, too late to change it"
            )
        skip = Skip(
            meal_id=meal_id,
            home_id=str(home.id),
            device_id=str(meal.device_id),
            label=_label(meal),
            skip_at=skip_at,
            due_at=now,
            # The portions on the server can still be lowered from before.
            original=None if old is None else old.original,
            lowered=[] if old is None else list(old.lowered),
        )
        skip.keep_until_served()
        return skip

    async def _apply(
        self, skip: Skip, now: datetime, done: str, change: Callable[[Any], Awaitable[Any]]
    ) -> None:
        """Save a skip, then carry it out. A failure puts the full meal back."""
        self._skips[skip.meal_id] = skip
        await self._save()
        try:
            async with asyncio.timeout(
                (skip.skip_at - now - meal_skip.LAST_CALL).total_seconds()
            ):
                await change(self._home(skip.home_id))
        except MealGone as err:
            del self._skips[skip.meal_id]
            await self._save()
            raise HomeAssistantError("The meal was deleted in the Philips app") from err
        except (HomeAssistantError, TimeoutError) as err:
            # It is open what the server has now. The full meal settles that.
            skip.end(now)
            outcome = await self._undo_now(skip, 1)
            raise HomeAssistantError(
                f"The meal at {skip.label} was not {done}: {_reason(err)}. {outcome}"
            ) from err

    def _planned_portions(self, meal_id: str, now: datetime) -> int | None:
        """Return the portions of the next occurrence of a meal."""
        skip = self._skips.get(meal_id)
        if skip is not None and skip.lowered:
            # After the meal, the lowered count only waits to be put back.
            return skip.portions if skip.is_upcoming(now) else skip.original
        meal = self._meal(meal_id)
        return None if meal is None else meal_skip.portions(meal.portion_amount)

    async def _read_meal(self, meal_id: str) -> None:
        """Take the current state of a meal from the server."""
        meal = self._meal(meal_id)
        home = None if meal is None else self._home_of(str(meal.device_id))
        if home is None:
            raise HomeAssistantError("The meal is not in the current meal list")
        try:
            async with asyncio.timeout(REQUEST_TIMEOUT):
                meals = await self._client.meals.get_meals(home)
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                f"Nothing was changed, the meals could not be read: {_reason(err)}"
            ) from err
        fresh = next((m for m in meals if str(m.id) == meal_id), None)
        if fresh is None:
            raise HomeAssistantError("The meal was deleted in the Philips app")
        self._set_local(
            meal_id,
            enabled=fresh.enabled,
            portion_amount=fresh.portion_amount,
            feed_time=fresh.feed_time,
            repeat_days=fresh.repeat_days,
        )
        skip = self._skips.get(meal_id)
        if (
            skip is not None
            and not skip.off
            and meal_skip.portions(fresh.portion_amount) not in skip.lowered
        ):
            # The count was changed in the app. That one is the normal count now.
            del self._skips[meal_id]
            await self._save()

    def _beyond_next(self) -> bool:
        """Return whether portions may come off a meal after the next one."""
        return self._entry.options.get(CONF_DEDUCT_BEYOND_NEXT, DEDUCT_BEYOND_NEXT_DEFAULT)

    def _upcoming(self, device):
        """Return the next meal that will be served, if any."""
        # A poll that started before a change can show the meal as it was.
        for skip in self._skips.values():
            self._show(skip)
        return next_occurrence(self._coordinator, device.id)

    def _skipped_before_next(self, device) -> Skip | None:
        """Return the skip of a meal that comes before the next served one."""
        occurrence = self._upcoming(device)
        now = dt_util.utcnow()
        return next(
            (
                skip
                for skip in self._skips.values()
                if skip.off
                and skip.device_id == str(device.id)
                and skip.is_upcoming(now)
                and (occurrence is None or skip.skip_at < occurrence.start)
            ),
            None,
        )

    def _next_meal(self, device):
        occurrence = self._upcoming(device)
        if occurrence is None or not occurrence.meal_id:
            raise HomeAssistantError("There is no next meal in the schedule")
        return occurrence

    def _check_cooldown(self, device) -> None:
        pressed_at = self._pressed_at.get(str(device.id))
        if pressed_at is None:
            return
        left = meal_skip.PRESS_COOLDOWN_SECONDS - (time.monotonic() - pressed_at)
        if left > 0:
            raise HomeAssistantError(
                f"The last press was a moment ago. Wait {int(left) + 1} seconds, "
                "because another press can affect the meal after next"
            )

    # Feeding

    async def _check_feeder_reachable(self, device) -> None:
        """Make sure that the one feed command has the best chance to work.

        The read also renews an expired Tuya session, so the feed command that
        follows does not fail on one.
        """
        if not getattr(self._client.auth, "id_token", None):
            raise HomeAssistantError(
                "Nothing was fed: the login has no id token. Sign in to the integration again"
            )
        try:
            offline = await self._read_offline(device)
        except Exception as err:  # noqa: BLE001
            raise HomeAssistantError(
                f"Nothing was fed: the feeder cloud does not answer ({_reason(err)})"
            ) from err
        if offline:
            raise HomeAssistantError("Nothing was fed: the feeder is offline")

    async def _read_offline(self, device) -> bool:
        """Return whether the cloud clearly says that the feeder is offline."""
        async with asyncio.timeout(FEED_TIMEOUT):
            definition = await self._client.get_cloud_device_definition(
                self._coordinator.tuya_device_id(device)
            )
        # An absent flag says nothing.
        return definition.get("isOnline", definition.get("cloudOnline")) is False

    async def _is_offline(self, device) -> bool:
        """Like _read_offline, but no answer counts as online.

        Only for a feed command that the cloud has accepted a moment ago.
        """
        try:
            return await self._read_offline(device)
        except Exception as err:  # noqa: BLE001
            _LOGGER.debug("Could not check whether the feeder is online: %s", _reason(err))
            return False

    async def _feed_once(self, device, amount: int) -> None:
        """Send the feed command exactly once.

        client.publish_cloud_dps sends a command again after any error, also
        after a timeout. The feeder may have served the first one by then.
        """
        device_id = self._coordinator.tuya_device_id(device)
        payload = {
            "devId": device_id,
            "gwId": device_id,
            "dps": json.dumps({feed_dp_id(device): amount}, separators=(",", ":")),
        }
        try:
            async with asyncio.timeout(FEED_TIMEOUT):
                session = await self._client.tuya_session(device_id)
        except Exception as err:  # noqa: BLE001 - nothing was sent yet
            raise FeedRefused(_reason(err)) from err
        try:
            async with asyncio.timeout(FEED_TIMEOUT):
                result = await session.client._call(  # noqa: SLF001
                    "thing.m.device.dp.publish", payload, version="1.0"
                )
        except (RuntimeError, aiohttp.ClientConnectorError) as err:
            # RuntimeError: the cloud answered with an error. ConnectorError: the
            # command never left. Anything else leaves the outcome open.
            raise FeedRefused(_reason(err)) from err
        if isinstance(result, dict) and (
            result.get("success") is False or result.get("errorCode") or result.get("errorMsg")
        ):
            raise FeedRefused(f"{result.get('errorCode')} {result.get('errorMsg')}")

    async def _undo_now(self, skip: Skip, attempts: int) -> str:
        """Put the full meal back into the schedule. Return the outcome as a sentence."""
        done = await self._restore(skip, attempts)
        await self._save()
        full = f" with all {skip.original} portions" if skip.lowered else ""
        if done:
            return f"The meal at {skip.label} stays scheduled{full}."
        return (
            f"It is not certain that the meal at {skip.label} is switched on{full}. Home "
            "Assistant keeps trying."
        )

    # Back to normal

    async def _restore(self, skip: Skip, attempts: int) -> bool:
        """Try to put a meal back to normal. Return whether it is done with."""
        home = self._home(skip.home_id)
        was_off = skip.off
        try:
            if home is None:
                raise HomeAssistantError("the home is not in the account right now")
            amount = await async_undo(self._client, home, skip, attempts)
        except MealGone:
            _LOGGER.info("The changed meal at %s was deleted in the app", skip.label)
        except HomeAssistantError as err:
            skip.record_failure(dt_util.utcnow())
            _LOGGER.warning(
                "The meal at %s could not be put back to normal (attempt %d): %s",
                skip.label, skip.failures, err,
            )
            if was_off and not skip.off:
                self._set_local(skip.meal_id, enabled=True)
            return False
        else:
            if was_off:
                self._set_local(skip.meal_id, enabled=True)
            if amount is not None:
                self._set_local(skip.meal_id, portion_amount=amount)
            _LOGGER.debug("The meal at %s is back to normal", skip.label)
        self._skips.pop(skip.meal_id, None)
        return True

    async def _restore_or_raise(self, skip: Skip) -> None:
        done = await self._restore(skip, ATTEMPTS)
        await self._save()
        if not done:
            raise HomeAssistantError(
                f"The meal is not back to normal: {skip.describe()}. Home Assistant "
                "keeps trying, or correct it in the Philips app"
            )

    async def _async_tick(self, _now: datetime | None = None) -> None:
        """Put back what is due. Independent of the poll.

        The coordinator stops to notify its listeners while the cloud stays
        down. That is when a meal that is not back to normal has to be reported.
        """
        if self._stopped or self._lock.locked():
            return
        now = dt_util.utcnow()
        due = [skip for skip in self._skips.values() if skip.is_due(now)]
        if not due:
            return
        async with self._lock:
            for skip in due:
                # An entity may have changed the skip while this waited.
                if self._skips.get(skip.meal_id) is skip and skip.is_due(now):
                    await self._restore(skip, 1)
            await self._save()

    # The app has the last word

    @callback
    def _handle_poll(self) -> None:
        """Look for skips that the user has overruled in the Philips app."""
        if self._stopped or not self._suspects():
            return
        self._entry.async_create_background_task(
            self._hass, self._async_check_suspects(), f"{DOMAIN} check skipped meals"
        )

    def _suspects(self) -> list[Skip]:
        data = self._coordinator.data or {}
        return meal_skip.suspects(
            self._skips.values(),
            {
                str(meal.id): (bool(meal.enabled), meal_skip.portions(meal.portion_amount))
                for meal in data.get("meals", [])
            },
            bool(data.get("meals_complete")),
            dt_util.utcnow(),
        )

    async def _async_check_suspects(self) -> None:
        """Ask the server again, because the poll can be older than the skip."""
        async with self._lock:
            # Evaluated again: the lock may have been held by the skip itself.
            suspects = [] if self._stopped else self._suspects()
            changed = False
            for skip in suspects:
                home = self._home(skip.home_id)
                if home is None:
                    continue
                try:
                    async with asyncio.timeout(REQUEST_TIMEOUT):
                        meals = await self._client.meals.get_meals(home)
                except Exception as err:  # noqa: BLE001 - the next poll asks again
                    _LOGGER.debug("Could not check a skipped meal: %s", _reason(err))
                    continue
                meal = next((m for m in meals if str(m.id) == skip.meal_id), None)
                if meal is not None and skip.matches(
                    bool(meal.enabled), meal_skip.portions(meal.portion_amount)
                ):
                    self._show(skip)
                    changed = True
                    continue
                _LOGGER.info("The meal at %s was changed in the app", skip.label)
                # Put back once more rather than only forgotten, in case the list
                # was outdated. A forgotten meal that is off stays off.
                skip.end(dt_util.utcnow())
                await self._restore(skip, 1)
                changed = True
            # Saving calls _handle_poll. After a check without an answer that
            # would start the next check at once, and so on without end.
            if changed:
                await self._save()

    # Shared state

    def _meal(self, meal_id: str):
        data = self._coordinator.data or {}
        return next((m for m in data.get("meals", []) if str(m.id) == meal_id), None)

    def _home(self, home_id: str):
        data = self._coordinator.data or {}
        return next((h for h in data.get("homes", []) if str(h.id) == home_id), None)

    def _home_of(self, device_id: str):
        data = self._coordinator.data or {}
        for home_id, devices in data.get("home_devices", {}).items():
            if any(str(device.id) == device_id for device in devices):
                return self._home(str(home_id))
        return None

    def _set_local(self, meal_id: str, **values: Any) -> None:
        """Show a confirmed change without a full poll of every device."""
        meal = self._meal(meal_id)
        if meal is not None:
            for name, value in values.items():
                setattr(meal, name, value)

    def _show(self, skip: Skip) -> None:
        """Show a meal in the state that its skip gave it."""
        if skip.off:
            self._set_local(skip.meal_id, enabled=False)
        elif skip.portions is not None:
            self._set_local(skip.meal_id, portion_amount=skip.portions)

    async def _save(self) -> None:
        await self._store.async_save(meal_skip.dump(self._skips.values()))
        self._publish()

    @callback
    def _publish(self) -> None:
        """Update the entities, the saved schedule filter and the repair issue."""
        self._coordinator.usual_meals = {
            skip.meal_id: {
                **({"enabled": True} if skip.off else {}),
                **({"portion_amount": skip.original} if skip.lowered else {}),
            }
            for skip in self._skips.values()
        }
        issue_id = _issue_id(self._entry.entry_id)
        off = sorted(s.describe() for s in self._skips.values() if s.needs_alert)
        if off:
            ir.async_create_issue(
                self._hass, DOMAIN, issue_id,
                is_fixable=False,
                severity=ir.IssueSeverity.ERROR,
                translation_key="meal_still_off",
                translation_placeholders={"meals": ", ".join(off)},
            )
        else:
            ir.async_delete_issue(self._hass, DOMAIN, issue_id)
        self._coordinator.async_update_listeners()


def _label(meal) -> str:
    """Return the local time of a meal."""
    start = next_meal_start(meal)
    return str(meal.feed_time) if start is None else f"{dt_util.as_local(start):%H:%M}"


def _notify_left_off(hass: HomeAssistant, entry_id: str, skips: Iterable[Skip]) -> None:
    """Tell the user about meals that nobody will put back to normal any more."""
    labels = sorted(skip.describe() for skip in skips)
    if labels:
        persistent_notification.async_create(
            hass,
            f"These meals are still switched off or smaller than usual: {', '.join(labels)}. "
            "Correct them in the Philips app.",
            "Pet feeder: meals are not back to normal",
            f"{DOMAIN}_left_off_{entry_id}",
        )


async def async_release_removed_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Switch the skipped meals of a removed entry on, then forget them.

    Home Assistant unloads an entry before it removes it, so the client of the
    entry is already closed here.
    """
    store = _store(hass, entry.entry_id)
    skips, _ = meal_skip.load(await store.async_load())
    left = list(skips)
    if skips:
        client = PetsSeriesClient(
            token_file=None,
            access_token=entry.data.get(CONF_ACCESS_TOKEN),
            refresh_token=entry.data.get(CONF_REFRESH_TOKEN),
            id_token=entry.data.get(CONF_ID_TOKEN),
        )
        try:
            await client.initialize()
            homes = {str(home.id): home for home in await client.get_homes()}
            for skip in skips:
                try:
                    await async_undo(client, homes[skip.home_id], skip)
                except MealGone:
                    pass
                except (KeyError, HomeAssistantError) as err:
                    _LOGGER.error(
                        "The meal at %s is not back to normal: %s", skip.label, _reason(err)
                    )
                    continue
                left.remove(skip)
        except Exception as err:  # noqa: BLE001 - the user is told below
            _LOGGER.error("Skipped meals could not be switched on again: %s", _reason(err))
        finally:
            await client.close()
    _notify_left_off(hass, entry.entry_id, left)
    ir.async_delete_issue(hass, DOMAIN, _issue_id(entry.entry_id))
    await store.async_remove()
