"""The actions that change the meal schedule: create_meal, update_meal, delete_meal.

A meal is named by its feeder and its time. The Philips backend refuses two
meals at the same time on one feeder, so the time is enough.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import time
from typing import Any

import voluptuous as vol

from homeassistant.core import HomeAssistant, ServiceCall
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import config_validation as cv
from homeassistant.helpers import device_registry as dr
from petsseries.models import Meal

from . import migration
from .const import DOMAIN
from .skip_manager import meal_label

# The Philips app takes 1 to 20 portions for a meal.
PORTIONS = vol.All(vol.Coerce(int), vol.Range(min=1, max=20))

# Philips numbers the weekdays from Monday, 1.
WEEKDAYS = {name: number for number, name in enumerate(cv.WEEKDAYS, start=1)}
DAYS = vol.All(cv.ensure_list, vol.Length(min=1), [vol.In(WEEKDAYS)])

CREATE_MEAL = vol.Schema(
    {
        vol.Required("device_id"): cv.string,
        vol.Required("time"): cv.time,
        vol.Required("portions"): PORTIONS,
        vol.Optional("name", default="Meal"): vol.All(cv.string, vol.Length(min=1)),
        vol.Optional("days", default=list(WEEKDAYS)): DAYS,
        vol.Optional("enabled", default=True): cv.boolean,
    }
)
UPDATE_MEAL = vol.All(
    vol.Schema(
        {
            vol.Required("device_id"): cv.string,
            vol.Required("time"): cv.time,
            vol.Optional("new_time"): cv.time,
            vol.Optional("portions"): PORTIONS,
            vol.Optional("name"): vol.All(cv.string, vol.Length(min=1)),
            vol.Optional("days"): DAYS,
            vol.Optional("enabled"): cv.boolean,
        }
    ),
    cv.has_at_least_one_key("new_time", "portions", "name", "days", "enabled"),
)
DELETE_MEAL = vol.Schema({vol.Required("device_id"): cv.string, vol.Required("time"): cv.time})


@dataclass(frozen=True)
class Feeder:
    """A feeder and what is needed to change its meals."""

    device_id: str
    home: Any
    client: Any
    coordinator: Any
    skips: Any


def _find_feeder(hass: HomeAssistant, registry_id: str) -> Feeder:
    """Return the feeder of a device in the device registry."""
    device = dr.async_get(hass).async_get(registry_id)
    philips_id = migration.philips_device_id(device.identifiers, DOMAIN) if device else None
    if philips_id is None:
        raise ServiceValidationError(f"{registry_id} is not a Philips Pet Series device")
    for loaded in hass.data.get(DOMAIN, {}).values():
        if not isinstance(loaded, dict) or "skips" not in loaded:
            # A flag for all entries together, or an entry that is still loading.
            continue
        data = loaded["coordinator"].data or {}
        homes = {str(home.id): home for home in data.get("homes", [])}
        for home_id, devices in data.get("home_devices", {}).items():
            if any(str(d.id) == philips_id for d in devices):
                return Feeder(
                    philips_id, homes[str(home_id)], loaded["client"], loaded["coordinator"],
                    loaded["skips"],
                )
    raise ServiceValidationError("The Philips account does not list this device right now")


async def _read_meals(feeder: Feeder) -> dict[str, Meal]:
    """Return the meals of a feeder by their local time, from the server."""
    meals = await feeder.client.meals.get_meals(feeder.home)
    return {meal_label(m): m for m in meals if str(m.device_id) == feeder.device_id}


def _meal_at(meals: dict[str, Meal], label: str) -> Meal:
    if label not in meals:
        times = ", ".join(sorted(meals)) or "none"
        raise ServiceValidationError(
            f"The feeder has no meal at {label}. Its meals are at: {times}"
        )
    return meals[label]


def _check_free(meals: dict[str, Meal], label: str) -> None:
    if label in meals:
        raise ServiceValidationError(f"The feeder already has a meal at {label}")


def _label(value: time) -> str:
    return f"{value:%H:%M}"


async def _create(feeder: Feeder, fields: dict[str, Any]) -> None:
    label = _label(fields["time"])
    _check_free(await _read_meals(feeder), label)
    created = await feeder.client.meals.create_meal(
        feeder.home,
        Meal(
            id="",
            name=fields["name"],
            portion_amount=fields["portions"],
            feed_time=label,
            repeat_days=sorted(WEEKDAYS[day] for day in fields["days"]),
            device_id=feeder.device_id,
            enabled=True,
            url="",
        ),
    )
    if not fields["enabled"]:
        # The backend creates a meal switched on.
        try:
            await feeder.client.meals.set_meal_enabled(feeder.home, created.id, False)
        except Exception as err:
            raise HomeAssistantError(
                f"The meal at {label} was created, but it is still switched on: {err}"
            ) from err


async def _update(feeder: Feeder, fields: dict[str, Any]) -> None:
    meals = await _read_meals(feeder)
    label = _label(fields["time"])
    meal = _meal_at(meals, label)
    skip = feeder.skips.skip_for(str(meal.id))
    if "enabled" in fields and skip is not None and skip.off:
        # The skip switches the meal on again later, whatever is set here.
        raise ServiceValidationError(
            f"The meal at {label} is skipped once right now. End the skip first, or try "
            "again after the meal"
        )
    changes: dict[str, Any] = {}
    if "new_time" in fields and (new_label := _label(fields["new_time"])) != label:
        _check_free(meals, new_label)
        changes["feed_time"] = new_label
    if "portions" in fields:
        changes["portion_amount"] = fields["portions"]
    if "name" in fields:
        changes["name"] = fields["name"]
    if "days" in fields:
        changes["repeat_days"] = sorted(WEEKDAYS[day] for day in fields["days"])
    if changes:
        await feeder.client.meals.update_meal(feeder.home, replace(meal, **changes))
    if "enabled" in fields and bool(meal.enabled) is not fields["enabled"]:
        await feeder.client.meals.set_meal_enabled(feeder.home, meal.id, fields["enabled"])


async def _delete(feeder: Feeder, fields: dict[str, Any]) -> None:
    meal = _meal_at(await _read_meals(feeder), _label(fields["time"]))
    await feeder.client.meals.delete_meal(feeder.home, meal.id)


def async_register(hass: HomeAssistant) -> None:
    """Register the three actions."""

    def action(change):
        async def handle(call: ServiceCall) -> None:
            feeder = _find_feeder(hass, call.data["device_id"])
            try:
                # A skip that is being saved or undone works on the same meals.
                async with feeder.skips.exclusive():
                    await change(feeder, dict(call.data))
            except HomeAssistantError:
                raise
            except Exception as err:
                raise HomeAssistantError(
                    f"Philips did not change the meal schedule: {str(err) or type(err).__name__}"
                ) from err
            finally:
                await feeder.coordinator.async_request_refresh()

        return handle

    hass.services.async_register(DOMAIN, "create_meal", action(_create), schema=CREATE_MEAL)
    hass.services.async_register(DOMAIN, "update_meal", action(_update), schema=UPDATE_MEAL)
    hass.services.async_register(DOMAIN, "delete_meal", action(_delete), schema=DELETE_MEAL)
