from __future__ import annotations

from homeassistant.components.switch import SwitchEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant, callback
from homeassistant.const import EntityCategory
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers.entity_platform import AddEntitiesCallback
from homeassistant.util import dt as dt_util

import logging

from petsseries.api import PetsSeriesClient

from . import DOMAIN, PhilipsPetsSeriesDataUpdateCoordinator
from .const import (
    CONF_DEDUCT_BEYOND_NEXT,
    CONF_DEDUCT_DISPENSED,
    DEDUCT_BEYOND_NEXT_DEFAULT,
    DEDUCT_DISPENSED_DEFAULT,
)
from .entity import PhilipsPetsSeriesEntity, device_listed, iter_home_devices, serves_meals
from .datapoints import datapoints
from .meals import next_meal_start

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Philips Pets Series switches."""
    coordinator: PhilipsPetsSeriesDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    client: PetsSeriesClient = hass.data[DOMAIN][config_entry.entry_id]["client"]
    _attr_entity_registry_enabled_default = True  # Add this line

    switches = [
        PhilipsPetsSeriesOptionSwitch(coordinator, config_entry, home, device, key)
        for home, device in iter_home_devices(coordinator)
        if serves_meals(coordinator, device)
        for key in OPTION_SWITCHES
    ]

    _setup_skip_switches(hass, config_entry, coordinator, async_add_entities)

    if not client.tuya_client and not getattr(client.auth, "id_token", None):
        async_add_entities(switches)
        return

    for home, device in iter_home_devices(coordinator):
            device_id = device.id
            device_settings = coordinator.data["settings"].get(device_id, {})

            # Iterate through all datapoints
            for dp_id, dp_info in datapoints.items():
                dp_code = dp_info["dpCode"]
                dp_type = dp_info["standardType"]
                dp_path = dp_info.get("path", "")

                if dp_type == "Boolean":
                    switches.append(PhilipsPetsSeriesSwitch(
                        coordinator, client, home, device, str(dp_id), dp_code, dp_path
                    ))

    # The switches of the home mode come from the backend, so each feeder
    # gets the ones its app has. A Pet Series feeder had three, a HomeID
    # feeder ten.
    for home, device in iter_home_devices(coordinator):
        mode_settings = coordinator.data.get("mode_settings", {}).get(device.id, {})
        for key, value in mode_settings.items():
            if isinstance(value, bool):
                switches.append(PhilipsPetsSeriesModeSwitch(coordinator, client, home, device, key))

    async_add_entities(switches)


# In the middle of the unique id. It must not start the id: entities whose id
# starts with "meal_" are removed as leftovers of old versions.
SKIP_MEAL = "_skip_meal_"


@callback
def _setup_skip_switches(hass, config_entry, coordinator, async_add_entities) -> None:
    """Add a skip switch for each meal, and follow changes of the schedule."""
    skips = hass.data[DOMAIN][config_entry.entry_id]["skips"]
    known: set[str] = set()

    @callback
    def follow_schedule() -> None:
        new = []
        for home, device in iter_home_devices(coordinator):
            for meal in coordinator.data.get("meals", []):
                unique_id = f"{device.id}{SKIP_MEAL}{meal.id}"
                if str(meal.device_id) == str(device.id) and unique_id not in known:
                    known.add(unique_id)
                    new.append(PhilipsPetsSeriesSkipMealSwitch(coordinator, skips, home, device, meal))
        if new:
            async_add_entities(new)

        # Only a complete list can say that a meal was deleted in the app.
        if not coordinator.last_update_success or not coordinator.data.get("meals_complete"):
            return
        current = {
            f"{meal.device_id}{SKIP_MEAL}{meal.id}" for meal in coordinator.data.get("meals", [])
        }
        registry = er.async_get(hass)
        for entry in er.async_entries_for_config_entry(registry, config_entry.entry_id):
            if SKIP_MEAL in entry.unique_id and entry.unique_id not in current:
                known.discard(entry.unique_id)
                registry.async_remove(entry.entity_id)

    follow_schedule()
    config_entry.async_on_unload(coordinator.async_add_listener(follow_schedule))


class PhilipsPetsSeriesSkipMealSwitch(PhilipsPetsSeriesEntity, SwitchEntity):
    """Skip the next occurrence of one meal.

    The switch goes off by itself when the meal is confirmed on again, a few
    minutes after its time.
    """

    _attr_icon = "mdi:food-off"

    def __init__(self, coordinator, skips, home, device, meal):
        super().__init__(coordinator, device, home)
        self._skips = skips
        self._meal_id = str(meal.id)
        self._attr_unique_id = f"{device.id}{SKIP_MEAL}{meal.id}"
        self._last_name = self._meal_name(meal)

    @staticmethod
    def _meal_name(meal) -> str:
        # By time, because the app names every meal "Meal".
        start = next_meal_start(meal)
        time = meal.feed_time if start is None else f"{dt_util.as_local(start):%H:%M}"
        return f"Skip meal {time}"

    def _meal(self):
        meals = (self.coordinator.data or {}).get("meals", [])
        return next((meal for meal in meals if str(meal.id) == self._meal_id), None)

    @property
    def name(self) -> str:
        meal = self._meal()
        if meal is not None:
            self._last_name = self._meal_name(meal)
        return self._last_name

    @property
    def available(self) -> bool:
        return super().available and self._meal() is not None

    @property
    def is_on(self) -> bool:
        skip = self._skips.skip_for(self._meal_id)
        return skip is not None and skip.off

    @property
    def extra_state_attributes(self):
        meal = self._meal()
        skip = self._skips.skip_for(self._meal_id)
        return {
            "portions": None if meal is None else meal.portion_amount,
            # Only while the portions are lowered for one occurrence.
            "usual_portions": None if skip is None else skip.original,
            "skipped_meal": skip.skip_at.isoformat() if self.is_on else None,
            "off_in_app": meal is not None and not self.is_on and not meal.enabled,
        }

    async def async_turn_on(self, **kwargs):
        await self._skips.async_skip(self._meal_id)

    async def async_turn_off(self, **kwargs):
        await self._skips.async_unskip(self._meal_id)


# Option -> (name, icon, default). The options dialog uses the same names.
OPTION_SWITCHES = {
    CONF_DEDUCT_DISPENSED: (
        "Meal plan: deduct dispensed food", "mdi:calendar-minus", DEDUCT_DISPENSED_DEFAULT
    ),
    CONF_DEDUCT_BEYOND_NEXT: (
        "Meal plan: deduct beyond next meal", "mdi:calendar-arrow-right", DEDUCT_BEYOND_NEXT_DEFAULT
    ),
}


class PhilipsPetsSeriesOptionSwitch(PhilipsPetsSeriesEntity, SwitchEntity):
    """An option of the integration, shown on the page of each feeder.

    The value lives only in the options of the entry. With several feeders, the
    switches of all of them show and change the same value.
    """

    _attr_entity_category = EntityCategory.CONFIG

    def __init__(self, coordinator, config_entry, home, device, key):
        super().__init__(coordinator, device, home)
        self._entry = config_entry
        self._key = key
        self._attr_unique_id = f"{device.id}_option_{key}"
        self._attr_name, self._attr_icon, self._default = OPTION_SWITCHES[key]

    @property
    def available(self) -> bool:
        # The value is local, so it can be changed while the cloud is down.
        return device_listed(self.coordinator, self._device.id)

    @property
    def is_on(self) -> bool:
        return self._entry.options.get(self._key, self._default)

    def _set(self, value: bool) -> None:
        options = {**self._entry.options, self._key: value}
        # SkipManager reads the option at each use. The reload that other options
        # need would cut the live stream for nothing.
        in_use = self.hass.data[DOMAIN][self._entry.entry_id]["settings_in_use"]
        in_use.record_saved_options(options)
        self.hass.config_entries.async_update_entry(self._entry, options=options)
        self.coordinator.async_update_listeners()

    async def async_turn_on(self, **kwargs):
        self._set(True)

    async def async_turn_off(self, **kwargs):
        self._set(False)


# Names and icons of the known home mode switches. A key that is not here
# still gets a switch, named after the key.
MODE_SWITCHES = {
    "device_active": ("Camera", "mdi:cctv"),
    "record_video_motion": ("Record video on motion", "mdi:record-rec"),
    "push_notification_motion": ("Motion notifications", "mdi:motion-sensor"),
    "push_notification_device_offline": ("Offline notifications", "mdi:wifi-off"),
    "push_notification_meal_enabled": ("Meal enabled notifications", "mdi:calendar-check"),
    "push_notification_meal_dispensed": ("Meal dispensed notifications", "mdi:food-drumstick"),
    "push_notification_meal_upcoming": ("Upcoming meal notifications", "mdi:clock-outline"),
    "push_notification_food_level_low": ("Low food notifications", "mdi:food-off"),
    "push_notification_food_outlet_stuck": ("Food outlet stuck notifications", "mdi:alert-circle"),
    "push_notification_desiccant_bag": ("Desiccant bag notifications", "mdi:water-off"),
}


class PhilipsPetsSeriesModeSwitch(PhilipsPetsSeriesEntity, SwitchEntity):
    """A switch of the home mode of a device on the Philips backend.

    "device_active" turns the camera on and off. The push_notification_*
    switches control the push notifications of the app.
    """

    def __init__(self, coordinator, client, home, device, key):
        super().__init__(coordinator, device, home)
        self._client = client
        self._key = key
        name, icon = MODE_SWITCHES.get(key, (key.replace("_", " ").capitalize(), "mdi:toggle-switch"))
        self._attr_unique_id = f"{device.id}_mode_{key}"
        self._attr_name = name
        self._attr_icon = icon
        if key != "device_active":
            self._attr_entity_category = EntityCategory.CONFIG

    def _settings(self) -> dict:
        data = self.coordinator.data or {}
        return data.get("mode_settings", {}).get(self._device.id, {})

    @property
    def is_on(self) -> bool | None:
        value = self._settings().get(self._key)
        return value if isinstance(value, bool) else None

    @property
    def available(self) -> bool:
        return super().available and isinstance(self._settings().get(self._key), bool)

    async def _async_set(self, value: bool) -> None:
        try:
            ok = await self._client.set_mode_setting(self._home, self._device.id, self._key, value)
        except Exception as e:
            raise HomeAssistantError(f"Failed to set {self._attr_name}: {e}") from e
        if not ok:
            raise HomeAssistantError(f"The Philips backend did not change {self._attr_name}")
        # A full refresh reads every device and event type again. Keep the
        # new value until the next scheduled refresh reads it back.
        self._settings()[self._key] = value
        self.async_write_ha_state()

    async def async_turn_on(self, **kwargs):
        await self._async_set(True)

    async def async_turn_off(self, **kwargs):
        await self._async_set(False)

class PhilipsPetsSeriesSwitch(PhilipsPetsSeriesEntity, SwitchEntity):
    """Representation of a Philips Pets Series switch."""

    def __init__(self, coordinator, client, home, device, dp_id, dp_code, dp_path):
        """Initialize the switch."""
        super().__init__(coordinator, device, home)
        self._client = client
        self._dp_id = dp_id
        self._dp_code = dp_code
        self._dp_path = dp_path
        self._attr_unique_id = f"{device.id}_switch_{dp_code}"
        # Home Assistant already prefixes the device name, so repeating it
        # here produced names like "Voederbak Video Osd (Voederbak)".
        self._attr_name = dp_code.replace('_', ' ').capitalize()
        self._attr_icon = "mdi:toggle-switch"

    _MISSING = object()

    def _dp_lookup(self, settings):
        """Return the datapoint value, or ``_MISSING`` when absent.

        The cloud status is keyed by numeric datapoint id and only gains the
        readable dpCode aliases when the alias pass runs, so a lookup by code
        alone reports the entity unavailable whenever the fallback status dict
        is in use.  Accept either key.
        """
        for key in (self._dp_code, self._dp_id, str(self._dp_id)):
            if key in settings:
                return settings[key]
        return self._MISSING

    def _get_settings(self):
        """Retrieve the correct settings dictionary based on dp_path."""
        device_settings = self.coordinator.data["settings"].get(self._device.id, {})
        if self._dp_path == "tuya_status":
            return device_settings.get("tuya_status", {})
        return device_settings

    @property
    def is_on(self) -> bool | None:
        """Return true if the switch is on, or None when unknown."""
        settings = self._get_settings()
        state = self._dp_lookup(settings)
        if state is self._MISSING:
            return None
        _LOGGER.debug(
            "Switch Entity [%s]: is_on = %s",
            self._attr_name,
            state,
        )
        return state

    @property
    def available(self):
        """Return True if entity is available."""
        settings = self._get_settings()
        is_available = self._dp_lookup(settings) is not self._MISSING
        if not is_available:
            _LOGGER.debug(
                "Switch Entity [%s] is unavailable. Device ID: %s, dp_code: %s",
                self._attr_name,
                self._device.id,
                self._dp_code,
            )
        return is_available

    async def async_turn_on(self, **kwargs):
        """Turn the switch on."""
        try:
            await self._client.publish_cloud_dps(
                self.coordinator.tuya_device_id(self._device),
                {self._dp_id: True},
            )
            await self.coordinator.async_request_refresh()
        except Exception as e:
            raise HomeAssistantError(f"Failed to turn on {self._attr_name}: {e}") from e

    async def async_turn_off(self, **kwargs):
        """Turn the switch off."""
        try:
            await self._client.publish_cloud_dps(
                self.coordinator.tuya_device_id(self._device),
                {self._dp_id: False},
            )
            await self.coordinator.async_request_refresh()
        except Exception as e:
            raise HomeAssistantError(f"Failed to turn off {self._attr_name}: {e}") from e
