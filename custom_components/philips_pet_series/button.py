from __future__ import annotations

import logging

from homeassistant.components.button import ButtonEntity
from homeassistant.config_entries import ConfigEntry
from homeassistant.core import HomeAssistant
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers.entity_platform import AddEntitiesCallback

from . import DOMAIN, PhilipsPetsSeriesDataUpdateCoordinator
from .datapoints import feed_dp_id
from .entity import PhilipsPetsSeriesEntity, iter_home_devices, serves_meals

_LOGGER = logging.getLogger(__name__)

async def async_setup_entry(
    hass: HomeAssistant,
    config_entry: ConfigEntry,
    async_add_entities: AddEntitiesCallback,
) -> None:
    """Set up the Philips Pets Series button entities."""
    coordinator: PhilipsPetsSeriesDataUpdateCoordinator = hass.data[DOMAIN][config_entry.entry_id]["coordinator"]
    client = hass.data[DOMAIN][config_entry.entry_id]["client"]

    skips = hass.data[DOMAIN][config_entry.entry_id]["skips"]

    buttons = []

    for home, device in iter_home_devices(coordinator):
            # Assuming you want one feed button per device
            if client.tuya_client or getattr(client.auth, "id_token", None):
                buttons.append(PhilipsPetsSeriesFeedButton(coordinator, client, skips, home, device))

            full_settings = coordinator.data.get("full_settings", {}).get(device.id)
            # Only feeders have the feeder_voice_audio_id setting.
            if getattr(client.auth, "id_token", None) and getattr(
                full_settings, "feeder_voice_audio_id", None
            ) is not None:
                buttons.append(PhilipsPetsSeriesPlayVoiceButton(coordinator, client, home, device))

            if serves_meals(coordinator, device):
                buttons.append(PhilipsPetsSeriesManualFedButton(coordinator, skips, home, device))
                buttons.append(PhilipsPetsSeriesPortionGivenButton(coordinator, skips, home, device))
                buttons.append(PhilipsPetsSeriesResetMealsButton(coordinator, skips, home, device))
                if getattr(client.auth, "id_token", None):
                    buttons.append(PhilipsPetsSeriesFeedAheadButton(coordinator, skips, home, device))

            # Check for filter settings to add Reset Filter button
            if full_settings and (
                getattr(full_settings, "filter_replacement_time", None)
                or getattr(full_settings, "filter_application_time", None)
                or (isinstance(full_settings, dict) and (
                    full_settings.get("filter_replacement_time")
                    or full_settings.get("filter_application_time")
                ))
            ):
                buttons.append(PhilipsPetsSeriesResetFilterButton(coordinator, client, home, device))

    async_add_entities(buttons)

class PhilipsPetsSeriesFeedButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Dispense a single portion.

    One press dispenses exactly one portion; the gram weight of a portion is
    reported by the "Portion size" sensor.  To dispense several portions at
    once, set the "Dispense portions now" number instead.
    """

    def __init__(self, coordinator, client, skips, home, device):
        """Initialize the feed button."""
        super().__init__(coordinator, device, home)
        self._client = client
        self._skips = skips
        self._attr_unique_id = f"{device.id}_feed_button"
        self._attr_name = "Feed one portion"
        self._attr_icon = "mdi:food-drumstick"
        _LOGGER.debug(f"Initialized feed button for device {device.id}")

    async def async_press(self) -> None:
        """Handle the button press to perform a single feed action."""
        _LOGGER.info(f"Feed button pressed for device {self._device.id} ({self._device.name})")
        try:
            # Keep this at one portion.
            dp_id = feed_dp_id(self._device)
            if getattr(self._client.auth, "id_token", None):
                sent = await self._client.publish_cloud_dps(
                    self.coordinator.tuya_device_id(self._device),
                    {dp_id: 1.0},
                )
            else:
                sent = await self.hass.async_add_executor_job(self._client.feed_num, 1)
            _LOGGER.info("Successfully triggered feed DP %s for device %s", dp_id, self._device.id)

            # The client returns False when it could not send the command.
            if sent:
                await self._skips.async_dispensed(self._device, 1)
            await self.coordinator.async_request_refresh()
        except Exception as e:
            raise HomeAssistantError(f"Failed to dispense food: {e}") from e


class PhilipsPetsSeriesFeedAheadButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Serve the next meal now, and skip it at its scheduled time."""

    _attr_icon = "mdi:clock-fast"
    _attr_name = "Feed next meal now"

    def __init__(self, coordinator, skips, home, device):
        super().__init__(coordinator, device, home)
        self._skips = skips
        self._attr_unique_id = f"{device.id}_feed_ahead_button"

    async def async_press(self) -> None:
        await self._skips.async_feed_ahead(self._device)


class PhilipsPetsSeriesManualFedButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Skip the next meal, because the animal was fed by hand."""

    _attr_icon = "mdi:hand-heart"
    _attr_name = "Skip next meal"

    def __init__(self, coordinator, skips, home, device):
        super().__init__(coordinator, device, home)
        self._skips = skips
        self._attr_unique_id = f"{device.id}_manual_fed_button"

    async def async_press(self) -> None:
        await self._skips.async_manual_fed(self._device)


class PhilipsPetsSeriesPortionGivenButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Take one portion off the next meal. This button dispenses nothing."""

    _attr_icon = "mdi:numeric-negative-1"
    _attr_name = "One portion given"

    def __init__(self, coordinator, skips, home, device):
        super().__init__(coordinator, device, home)
        self._skips = skips
        self._attr_unique_id = f"{device.id}_portion_given_button"

    async def async_press(self) -> None:
        await self._skips.async_portion_given(self._device)


class PhilipsPetsSeriesResetMealsButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Undo all changes, and switch on what was switched off in the app."""

    _attr_icon = "mdi:restore"
    _attr_name = "Switch all meals on"

    def __init__(self, coordinator, skips, home, device):
        super().__init__(coordinator, device, home)
        self._skips = skips
        self._attr_unique_id = f"{device.id}_reset_meals_button"

    async def async_press(self) -> None:
        await self._skips.async_reset(self._home, self._device)


class PhilipsPetsSeriesPlayVoiceButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Play the meal voice on the feeder, as the test button in the app does."""

    _attr_icon = "mdi:play-circle-outline"

    def __init__(self, coordinator, client, home, device):
        super().__init__(coordinator, device, home)
        self._client = client
        self._attr_unique_id = f"{device.id}_play_voice_button"
        self._attr_name = "Play meal voice"

    async def async_press(self) -> None:
        try:
            await self._client.play_voice(self.coordinator.tuya_device_id(self._device))
        except Exception as err:
            raise HomeAssistantError(f"Failed to play the meal voice: {err}") from err


class PhilipsPetsSeriesResetFilterButton(PhilipsPetsSeriesEntity, ButtonEntity):
    """Representation of a Philips Pets Series reset filter button."""

    def __init__(self, coordinator, client, home, device):
        """Initialize the reset filter button."""
        super().__init__(coordinator, device, home)
        self._client = client
        self._attr_unique_id = f"{device.id}_reset_filter_button"
        self._attr_name = "Reset filter"
        self._attr_icon = "mdi:filter-remove"

    async def async_press(self) -> None:
        """Handle the button press to reset the filter."""
        _LOGGER.info(f"Reset filter button pressed for device {self._device.id}")
        try:
            await self._client.devices_manager.reset_filter(self._home, self._device)
            _LOGGER.info(f"Successfully reset filter for device {self._device.id}")
            await self.coordinator.async_request_refresh()
        except Exception as e:
            raise HomeAssistantError(f"Failed to reset the filter: {e}") from e
