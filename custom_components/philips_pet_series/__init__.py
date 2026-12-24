from __future__ import annotations

import asyncio
from dataclasses import replace
import ipaddress
import json
import datetime as dt
import logging
import os
import time
from datetime import timedelta

from homeassistant.config_entries import ConfigEntry
from homeassistant.const import Platform
from homeassistant.core import HomeAssistant, callback
from homeassistant.helpers import device_registry as dr
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.exceptions import ConfigEntryAuthFailed, ConfigEntryNotReady
from homeassistant.loader import async_get_integration
from homeassistant.helpers.update_coordinator import DataUpdateCoordinator, UpdateFailed
from homeassistant.helpers.storage import Store
from homeassistant.util import dt as dt_util

_LOGGER = logging.getLogger(__name__)

try:
    import petsseries
except ImportError as e:
    _LOGGER.error("Failed to import petsseries module: %s", e)
    raise

from petsseries.models import Event

from petsseries import PetsSeriesClient

from .const import (
    CONF_COUNTRY,
    CONF_ID_TOKEN,
    CONF_LANGUAGE,
    CONF_TIMEZONE,
    COUNTRY_DIAL_CODES,
    DOMAIN,
    REMOVED_DP_SENSORS,
)
from . import eventlog, firmware, meal_actions, migration, websocket
from .bridge import PhilipsCameraBridgeManager
from .frontend import JSModuleRegistration
from .lanbeacon import BeaconListener
from .datapoints import datapoints
from .entry_settings import SettingsInUse
from .skip_manager import SkipManager, async_release_removed_entry

PLATFORMS = [
    Platform.BINARY_SENSOR,
    Platform.EVENT,
    Platform.SWITCH,
    Platform.SENSOR,
    Platform.SELECT,
    Platform.NUMBER,
    Platform.BUTTON,
    Platform.CALENDAR,
    Platform.IMAGE,
    Platform.CAMERA,
    Platform.UPDATE,
]

SCAN_INTERVAL = timedelta(minutes=5)

# Days of event history to request.  Enough that entities survive a local
# midnight rollover and a fault raised late in the evening stays visible.
EVENT_HISTORY_DAYS = 7

# Events per type and query. The backend default is 50, newest first, and one
# camera feeder logged 42 motion events in 11 hours. With 200, the most that
# HomeID accepts, a busy camera must log 200 events before it hides the newest
# event of a second device in the same home.
EVENT_PAGE_SIZE = 200

# Event queries that run at the same time for one home. One query took about
# 45 ms on the Pet Series backend (measured 2026-12-24), and a home has nine.
PARALLEL_EVENT_QUERIES = 3

# Seconds between two reads of a feeder's voice recordings. The list changes
# only when the user records a voice in the app, and each read is a Tuya cloud
# call. A poll reads the list sooner when the active voice is not in it.
VOICE_REFRESH_SECONDS = 3600


class PhilipsPetsSeriesDataUpdateCoordinator(DataUpdateCoordinator):
    """Coordinator to fetch data for Philips Pets Series sensors."""

    def __init__(
        self,
        hass: HomeAssistant,
        client: PetsSeriesClient,
        tuya_device_id: str | None = None,
        entry_id: str | None = None,
    ):
        """Initialize the coordinator."""
        super().__init__(
            hass,
            _LOGGER,
            name=DOMAIN,
            update_interval=SCAN_INTERVAL,
        )
        self._client = client
        self._tuya_device_id = tuya_device_id
        self._ota_store = Store(hass, 1, f"{DOMAIN}.ota_history")
        self.ota_history: dict[str, list[dict]] = {}
        # The last meal schedule of each feeder. A feeder that moves to another
        # app loses its meals, and the "new device id" repair creates them
        # again from here.
        self._meal_store = Store(hass, 1, f"{DOMAIN}.meal_schedules.{entry_id or 'default'}")
        self.saved_meals: dict[str, dict] | None = None
        # What is usual for the meals that SkipManager has changed for one
        # occurrence: meal id -> fields.
        self.usual_meals: dict[str, dict] = {}
        # time.monotonic() of the last voice recordings read, per device.
        self._voice_read_at: dict[str, float] = {}

    def tuya_device_id(self, device) -> str:
        """Return the Tuya devId associated with a Philips device."""
        return getattr(device, "vendor_id", None) or self._tuya_device_id or device.id

    async def _load_ota_history(self) -> None:
        """Load previously observed OTA metadata once per coordinator."""
        if self.ota_history:
            return
        stored = await self._ota_store.async_load()
        if isinstance(stored, dict):
            self.ota_history = stored

    async def _save_ota_records(self, device_id: str, records: list[dict]) -> None:
        """Persist OTA records so signed URLs are captured when offered."""
        if not records:
            return
        self.ota_history[device_id] = records
        await self._ota_store.async_save(self.ota_history)

    async def async_load_saved_meals(self) -> dict[str, dict]:
        """Return the saved meal schedules, loaded once."""
        if self.saved_meals is None:
            stored = await self._meal_store.async_load()
            self.saved_meals = stored if isinstance(stored, dict) else {}
        return self.saved_meals

    async def _save_meal_schedules(self, devices: list, meals: list) -> None:
        """Save the schedule of each listed device that has meals."""
        saved = await self.async_load_saved_meals()
        names = {str(device.id): str(device.name) for device in devices}
        # A skipped meal is off for hours, not for good. Saved as off, a later
        # restore on a new device would leave it off.
        meals = [replace(meal, **self.usual_meals.get(str(meal.id), {})) for meal in meals]
        current = migration.schedules(devices, meals)
        if migration.merge_saved(saved, current, names, dt_util.utcnow().isoformat()):
            await self._meal_store.async_save(saved)

    async def async_forget_meals(self, device_id: str) -> None:
        """Drop the saved schedule of a device that Home Assistant removed."""
        saved = await self.async_load_saved_meals()
        if saved.pop(device_id, None) is not None:
            await self._meal_store.async_save(saved)

    async def _fetch_events_of_home(
        self,
        home,
        home_devices: list,
        event_types: list,
        from_date: dt.datetime,
        to_date: dt.datetime,
    ) -> dict[str, list]:
        """Return the events of one home, keyed by "<home id>_<event type>".

        A type whose query failed is left out of the result.
        """
        free_query_slots = asyncio.Semaphore(PARALLEL_EVENT_QUERIES)

        async def fetch_type(event_type) -> tuple[str, list] | None:
            type_name = str(getattr(event_type, "value", event_type))
            try:
                async with free_query_slots:
                    events = await self._client.events.get_events(
                        home,
                        from_date=from_date,
                        to_date=to_date,
                        types=str(event_type),
                        size=EVENT_PAGE_SIZE,
                    )
            except Exception as err:  # noqa: BLE001 - one type must not stop the update
                _LOGGER.warning(
                    "Failed to fetch events %s for home %s: %s", event_type, home.id, err
                )
                return None
            if _LOGGER.isEnabledFor(logging.DEBUG):
                _LOGGER.debug(
                    "Events in home %s from %s to %s: %s",
                    eventlog.short_id(home.id),
                    from_date.isoformat(),
                    to_date.isoformat(),
                    eventlog.describe_events(type_name, events, home_devices),
                )
            return f"{home.id}_{type_name}", events

        results = await asyncio.gather(*(fetch_type(t) for t in event_types))
        return dict(result for result in results if result is not None)

    async def _async_update_data(self):
        """Fetch data from API."""
        try:
            await self._load_ota_history()
            try:
                homes = await self._client.get_homes()
            except RuntimeError as err:
                # A config-entry reload can leave the old aiohttp session
                # closed while the coordinator task is still winding down.
                if "Session is closed" not in str(err):
                    raise
                self._client.session = None
                homes = await self._client.get_homes()
            # Every home of the account is polled. A feeder that moves to the
            # HomeID app lands in a home that did not exist at sign-in.
            devices = []
            # False when a device list could not be read: a device missing
            # from it then does not mean the device is gone.
            devices_complete = True
            meal_devices = []
            home_devices_by_home = {}
            meals = []
            # False when a meal list could not be read: a meal missing from
            # it then does not mean the meal is gone.
            meals_complete = True
            events_by_home_and_type = {}
            invites_by_home = {}
            settings = {}
            # The switches of the home mode of each device, as the backend
            # gives them. settings[device.id] also holds tuya_status.
            mode_settings = {}
            full_settings = {}
            firmware_info = {}
            product_firmware_info = {}
            device_definitions = {}
            # The meal voice recordings of each feeder, from the Tuya cloud.
            voice_recordings = {}
            event_types = Event.get_event_types()
            tuya_status = None
            use_local_tuya = False
            if self._client.tuya_client:
                try:
                    configured_ip = getattr(self._client.tuya_client.device, "address", None)
                    use_local_tuya = bool(configured_ip and ipaddress.ip_address(configured_ip).is_private)
                except (ValueError, AttributeError):
                    use_local_tuya = False
            if use_local_tuya:
                try:
                    # This is account/device-global; fetching it once avoids one
                    # blocking LAN request per device on every coordinator cycle.
                    tuya_status = await asyncio.to_thread(self._client.get_tuya_status)
                except Exception as err:
                    _LOGGER.warning("Failed to fetch Tuya status: %s", err)
            now = dt_util.now()
            # Look back several days rather than only at today: a midnight-only
            # window empties every event-derived entity at local midnight, which
            # made "last event" sensors go unknown and fault conditions clear
            # themselves on the date rollover instead of when actually resolved.
            from_date = now.replace(
                hour=0, minute=0, second=0, microsecond=0
            ) - timedelta(days=EVENT_HISTORY_DAYS)
            to_date = now.replace(hour=0, minute=0, second=0, microsecond=0) + timedelta(
                days=1
            )

            for home in homes:
                try:
                    home_devices = await self._client.get_devices(home)
                    home_devices_by_home[home.id] = home_devices
                    devices.extend(home_devices)
                    _LOGGER.debug("Fetched %d devices for home %s", len(home_devices), home.id)
                except Exception as e:
                    _LOGGER.warning("Failed to fetch devices for home %s: %s", home.id, e)
                    devices_complete = False
                    meals_complete = False
                    continue

                events_by_home_and_type.update(
                    await self._fetch_events_of_home(
                        home, home_devices, event_types, from_date, to_date
                    )
                )

                # Fetch settings for devices
                for device in home_devices:
                    try:
                        device_settings = await self._client.get_settings(home, device.id)
                        settings[device.id] = device_settings or {}
                        mode_settings[device.id] = dict(settings[device.id])
                    except Exception as e:
                        _LOGGER.warning("Failed to fetch settings for device %s: %s", device.id, e)
                        settings[device.id] = {}
                        mode_settings[device.id] = {}

                    # Fetch full settings
                    try:
                        device_full_settings = await self._client.devices_manager.get_device_settings(home, device)
                        full_settings[device.id] = device_full_settings
                    except Exception as e:
                        _LOGGER.warning("Failed to fetch full settings for device %s: %s", device.id, e)

                    # Prefer the app-compatible cloud DP status. TinyTuya is
                    # only a fallback for installations with a real LAN IP.
                    if device.id in settings:
                        try:
                            cloud_device_id = self.tuya_device_id(device)
                            device_definitions[device.id] = await self._client.get_cloud_device_definition(
                                cloud_device_id
                            )
                            cloud_status = await self._client.get_cloud_device_status(
                                cloud_device_id
                            )
                            if isinstance(cloud_status.get("dps"), str):
                                cloud_status = {**cloud_status, **json.loads(cloud_status["dps"])}
                            elif isinstance(cloud_status.get("dps"), dict):
                                cloud_status = {**cloud_status, **cloud_status["dps"]}
                            for dp_id, dp_info in datapoints.items():
                                if str(dp_id) in cloud_status:
                                    cloud_status[dp_info["dpCode"]] = cloud_status[str(dp_id)]
                            # The current app uses DP 101 for PAW3300/3320
                            # quick feeding; older models use DP 201.
                            if device.product_ctn in {"PAW3300", "PAW3320"} and "101" in cloud_status:
                                cloud_status["feed_num"] = cloud_status["101"]
                            settings[device.id]["tuya_status"] = cloud_status
                        except Exception as err:
                            _LOGGER.debug("Cloud DP status unavailable for %s: %s", device.id, err)
                            # Never store None: a present-but-None tuya_status
                            # makes every entity's .get("tuya_status", {}).get()
                            # chain crash on add and drop the entity for the
                            # whole session. Fall back to an empty dict so
                            # entities load and simply report unavailable until
                            # the next successful cloud refresh.
                            settings[device.id]["tuya_status"] = tuya_status or {}

                    try:
                        firmware_info[device.id] = await self._client.get_cloud_firmware_info(
                            self.tuya_device_id(device)
                        )
                    except Exception as err:
                        _LOGGER.debug("Cloud OTA metadata unavailable for %s: %s", device.id, err)
                        firmware_info[device.id] = []
                    try:
                        product_firmware_info[device.id] = await self._client.get_product_firmware_info(
                            str(device.product_id or ""), device.id
                        )
                    except Exception as err:
                        _LOGGER.debug("Product OTA metadata unavailable for %s: %s", device.id, err)
                        product_firmware_info[device.id] = []
                    await self._save_ota_records(
                        device.id,
                        firmware_info[device.id] or product_firmware_info[device.id],
                    )
                    # Only feeders have the feeder_voice_audio_id setting.
                    voice = getattr(full_settings.get(device.id), "feeder_voice_audio_id", None)
                    if voice is not None:
                        last = (self.data or {}).get("voice_recordings", {}).get(device.id, [])
                        read_at = self._voice_read_at.get(device.id)
                        stale = (
                            read_at is None
                            or time.monotonic() - read_at >= VOICE_REFRESH_SECONDS
                            or (voice.audio_id and all(r.id != voice.audio_id for r in last))
                        )
                        voice_recordings[device.id] = last
                        if stale:
                            try:
                                voice_recordings[device.id] = (
                                    await self._client.get_voice_recordings(
                                        self.tuya_device_id(device)
                                    )
                                )
                            except Exception as err:
                                # Keep the last list, so the voice select does
                                # not lose its options on one failed read.
                                _LOGGER.debug(
                                    "Voice recordings unavailable for %s: %s", device.id, err
                                )
                            # A failed read also waits, so a broken Tuya
                            # session is not asked again on every poll.
                            self._voice_read_at[device.id] = time.monotonic()

                # Fetch meals
                try:
                    home_meals = await self._client.meals.get_meals(home)
                    meals.extend(home_meals)
                    meal_devices.extend(home_devices)
                    _LOGGER.debug("Fetched %d meals for home %s", len(home_meals), home.id)
                except Exception as e:
                    _LOGGER.warning("Failed to fetch meals for home %s: %s", home.id, e)
                    meals_complete = False

                # Fetch invites
                try:
                    home_invites = await self._client.homes_manager.get_invites(home)
                    invites_by_home[home.id] = home_invites
                    _LOGGER.debug("Fetched %d invites for home %s", len(home_invites), home.id)
                except Exception as e:
                    _LOGGER.warning("Failed to fetch invites for home %s: %s", home.id, e)

            try:
                await self._save_meal_schedules(meal_devices, meals)
            except Exception as err:  # noqa: BLE001 - a store error must not stop the update
                _LOGGER.warning("Failed to save the meal schedules: %s", err)

            base_data = {}
            base_data["tuya_status"] = tuya_status
            base_data["device_definitions"] = device_definitions

            # Fetch discovery config
            try:
                discovery_config = await self._client.discovery_manager.get_discovery_config()
                base_data["discovery_config"] = discovery_config
            except Exception as e:
                _LOGGER.warning("Failed to fetch discovery config: %s", e)
                base_data["discovery_config"] = None

            return {
                "homes": homes,
                "home_devices": home_devices_by_home,
                "devices": devices,
                "devices_complete": devices_complete,
                "meals": meals,
                "meals_complete": meals_complete,
                "invites": invites_by_home,
                "events_by_home_and_type": events_by_home_and_type,
                "event_types": event_types,
                "settings": settings,
                "mode_settings": mode_settings,
                "full_settings": full_settings,
                "voice_recordings": voice_recordings,
                "firmware_info": firmware_info,
                "device_definitions": device_definitions,
                "product_firmware_info": product_firmware_info,
                "ota_history": self.ota_history,
                "base_data": base_data,
            }
        except ConfigEntryAuthFailed:
            # Re-raise auth failures so they can be handled properly
            raise
        except Exception as err:
            _LOGGER.exception("Error communicating with API: %s", err)
            raise UpdateFailed(f"Error communicating with API: {err}") from err


async def async_setup_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Set up Philips Pets Series from a config entry."""
    # Merge options into data for backward compatibility
    data = {**entry.data, **entry.options}

    # Regional metadata sent in the Tuya mobile requests: from the config entry
    # if the user chose it, else Home Assistant's own config, else neutral
    # defaults. Nothing region-specific is hardcoded in the package.
    os.environ["PETSERIES_TUYA_TIMEZONE"] = (
        data.get(CONF_TIMEZONE) or hass.config.time_zone or "UTC"
    )
    os.environ["PETSERIES_TUYA_LANG"] = (
        data.get(CONF_LANGUAGE) or hass.config.language or "en"
    ).split("-")[0]
    _country = (data.get(CONF_COUNTRY) or hass.config.country or "").upper()
    dial_code = COUNTRY_DIAL_CODES.get(_country, "1")
    os.environ["PETSERIES_TUYA_COUNTRY_CODE"] = dial_code

    access_token = data.get("access_token")
    refresh_token = data.get("refresh_token")
    id_token = data.get(CONF_ID_TOKEN)
    settings_in_use = SettingsInUse(entry.data, entry.options)

    async def save_tokens_callback(
        access_token: str, refresh_token: str, refreshed_id_token: str | None = None
    ) -> None:
        """Save tokens to config entry."""
        _LOGGER.debug("Saving new tokens to config entry")
        data_with_new_tokens = {
            **entry.data,
            "access_token": access_token,
            "refresh_token": refresh_token,
            CONF_ID_TOKEN: refreshed_id_token or entry.data.get(CONF_ID_TOKEN),
        }
        settings_in_use.record_saved_data(data_with_new_tokens)
        hass.config_entries.async_update_entry(entry, data=data_with_new_tokens)

    client = PetsSeriesClient(
        token_file=None,
        access_token=access_token,
        refresh_token=refresh_token,
        id_token=id_token,
        token_save_callback=save_tokens_callback,
    )
    # The environment variable is shared by all entries. The client keeps
    # this entry's dial code for its own HomeID Tuya login.
    client.tuya_country_code = dial_code
    try:
        await client.initialize()
    except Exception as e:
        _LOGGER.error(f"Error initializing Philips Pets Series client: {e}")
        if "invalid_client" in str(e):
            raise ConfigEntryAuthFailed(
                "Invalid client credentials. Please re-authenticate."
            ) from e
        else:
            _LOGGER.error("Unexpected error during client initialization.")
            return False

    coordinator = PhilipsPetsSeriesDataUpdateCoordinator(
        hass,
        client,
        entry_id=entry.entry_id,
    )

    await coordinator.async_config_entry_first_refresh()

    hass.data.setdefault(DOMAIN, {})
    hass.data[DOMAIN][entry.entry_id] = {
        "client": client,
        "coordinator": coordinator,
        "settings_in_use": settings_in_use,
    }

    bridge = PhilipsCameraBridgeManager(hass, entry, client, coordinator)
    try:
        await bridge.async_start()
    except Exception as err:
        await client.close()
        hass.data[DOMAIN].pop(entry.entry_id, None)
        raise ConfigEntryNotReady(
            f"Unable to start the built-in camera bridge: {err}"
        ) from err
    hass.data[DOMAIN][entry.entry_id]["bridge"] = bridge

    # Passive LAN beacon watch: gives each feeder's current address and a
    # cloud-independent presence signal. Optional -- a container on Docker's
    # bridge network never sees the broadcast.
    beacons = BeaconListener()
    await beacons.async_start()
    hass.data[DOMAIN][entry.entry_id]["beacons"] = beacons

    skips = SkipManager(hass, entry, client, coordinator)
    await skips.async_start()
    hass.data[DOMAIN][entry.entry_id]["skips"] = skips

    # Camera streaming mode is read at bridge start, so apply option changes by
    # reloading the entry. A token save is no such change.
    entry.async_on_unload(entry.add_update_listener(_async_update_listener))

    _async_migrate_unique_ids(hass, entry)
    _async_remove_stale_entities(hass, entry)

    await hass.config_entries.async_forward_entry_setups(entry, PLATFORMS)

    @callback
    def _async_after_update() -> None:
        _async_check_gone_devices(hass, entry, coordinator)
        hass.async_create_task(bridge.async_sync_devices())

    entry.async_on_unload(coordinator.async_add_listener(_async_after_update))
    _async_check_gone_devices(hass, entry, coordinator)

    # Register services
    await async_setup_services(hass, client)

    await _async_setup_frontend(hass)

    return True


async def _async_setup_frontend(hass: HomeAssistant) -> None:
    """Serve the bundled Lovelace cards and register the websocket command.

    Both are global rather than per-entry, so a second config entry must not
    register them twice.
    """
    if hass.data[DOMAIN].get("frontend_registered"):
        return
    hass.data[DOMAIN]["frontend_registered"] = True

    websocket.async_register(hass)

    integration = await async_get_integration(hass, DOMAIN)
    await JSModuleRegistration(hass, str(integration.version)).async_register()


async def async_migrate_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Remove legacy manual camera options from pre-bundled-bridge entries."""
    if entry.version >= 4:
        return True
    obsolete = {
        "tuya_client_id",
        "tuya_ip",
        "tuya_local_key",
        "tuya_version",
        "stream_url",
    }
    data = {key: value for key, value in entry.data.items() if key not in obsolete}
    options = {key: value for key, value in entry.options.items() if key not in obsolete}
    hass.config_entries.async_update_entry(
        entry,
        data=data,
        options=options,
        version=4,
    )
    _LOGGER.info("Migrated Philips integration to automatic camera streaming")
    return True


async def async_setup_services(hass: HomeAssistant, client: PetsSeriesClient):
    """Set up custom services for Philips Pets Series."""
    if hass.data.get(DOMAIN, {}).get("services_registered"):
        return

    from homeassistant.helpers import config_validation as cv
    import voluptuous as vol
    from petsseries import HomeInviteRole

    async def handle_create_home(call):
        """Handle the create_home service."""
        name = call.data.get("name")
        if not name:
            _LOGGER.error("Service create_home: 'name' is required")
            return

        try:
            home = await client.homes_manager.create_home(name)
            _LOGGER.info("Created home: %s (%s)", home.name, home.id)
            # Trigger coordinator refresh to pick up new home
            for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
                coordinator = entry_data.get("coordinator")
                if coordinator:
                    await coordinator.async_request_refresh()
        except Exception as e:
            _LOGGER.exception("Failed to create home: %s", e)

    async def handle_send_home_invite(call):
        """Handle the send_home_invite service."""
        home_id = call.data.get("home_id")
        email = call.data.get("email")
        label = call.data.get("label")
        role_str = call.data.get("role", "MEMBER")

        if not all([home_id, email, label]):
            _LOGGER.error("Service send_home_invite: 'home_id', 'email', and 'label' are required")
            return

        try:
            role = HomeInviteRole(role_str)
        except (ValueError, TypeError) as e:
            _LOGGER.error("Invalid role '%s': %s", role_str, e)
            return

        # Find home object
        try:
            homes = await client.get_homes()
            home = next((h for h in homes if h.id == home_id), None)

            if not home:
                _LOGGER.error("Home with ID %s not found", home_id)
                return

            await client.homes_manager.send_invite(home, email, label, role)
            _LOGGER.info("Sent invite to %s for home %s", email, home.name)
            # Trigger coordinator refresh to pick up new invite
            for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
                coordinator = entry_data.get("coordinator")
                if coordinator:
                    await coordinator.async_request_refresh()
        except Exception as e:
            _LOGGER.exception("Failed to send invite: %s", e)

    async def handle_add_device(call):
        """Handle the add_device service."""
        home_id = call.data.get("home_id")
        product_ctn = call.data.get("product_ctn")

        if not all([home_id, product_ctn]):
            _LOGGER.error("Service add_device: 'home_id' and 'product_ctn' are required")
            return

        try:
            homes = await client.get_homes()
            home = next((h for h in homes if h.id == home_id), None)

            if not home:
                _LOGGER.error("Home with ID %s not found", home_id)
                return

            await client.devices_manager.add_device(home, product_ctn)
            _LOGGER.info("Added device %s to home %s", product_ctn, home.name)
            # Trigger coordinator refresh to pick up new device
            for entry_id, entry_data in hass.data.get(DOMAIN, {}).items():
                coordinator = entry_data.get("coordinator")
                if coordinator:
                    await coordinator.async_request_refresh()
        except Exception as e:
            _LOGGER.exception("Failed to add device: %s", e)

    async def handle_reset_device_filter(call):
        """Handle the reset_device_filter service."""
        # This one is tricky because we need the home and device object.
        # Targets are usually entity IDs.
        # We can iterate over the targets and map them to devices.
        # For simplicity, let's accept device_id and home_id as fields for now if not using targets,
        # but using targets is better.
        # Let's try to map from entity registry if possible, or iterate coordinator data.

        # NOTE: Simplified implementation expecting direct params or entity_id mapping
        # If calling from generic service, we might need to lookup device.
        # For now, let's just use home_id and device_id from fields to be safe.
        pass

    hass.services.async_register(DOMAIN, "create_home", handle_create_home)
    hass.services.async_register(DOMAIN, "send_home_invite", handle_send_home_invite)
    hass.services.async_register(DOMAIN, "add_device", handle_add_device)
    meal_actions.async_register(hass)
    hass.data.setdefault(DOMAIN, {})["services_registered"] = True
    # hass.services.async_register(DOMAIN, "reset_device_filter", handle_reset_device_filter)


@callback
def _async_migrate_unique_ids(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Re-key entities whose unique_id changed, keeping their history.

    The cloud-version sensor used a fixed unique_id that collided between
    accounts.  Renaming it in place preserves the existing entity instead of
    orphaning it and creating a duplicate alongside.
    """
    registry = er.async_get(hass)
    migrations = (("sensor", "philips_pet_series_api_version", f"{entry.entry_id}_api_version"),)
    for domain, old_unique_id, new_unique_id in migrations:
        entity_id = registry.async_get_entity_id(domain, DOMAIN, old_unique_id)
        if entity_id is None:
            continue
        if registry.async_get_entity_id(domain, DOMAIN, new_unique_id) is not None:
            # The new id already exists; leave both alone rather than clashing.
            continue
        _LOGGER.debug("Migrating unique_id %s -> %s", old_unique_id, new_unique_id)
        registry.async_update_entity(entity_id, new_unique_id=new_unique_id)


@callback
def _async_remove_stale_entities(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Delete registry entries this integration no longer provides.

    Entities that stop being created are otherwise restored as permanently
    unavailable, so dropping a datapoint would leave dead rows behind.
    """
    registry = er.async_get(hass)
    stale_suffixes = tuple(f"_tuya_dp_{dp_id}" for dp_id in REMOVED_DP_SENSORS) + (
        "_number_food_weight",
        "_number_feed_abnormal",
    )
    stale_unique_ids: set[str] = set()

    # The MCU firmware sensor is only created for hardware that reports an MCU
    # module, so drop it for devices that do not -- but leave it untouched on
    # devices where it is still provided.
    coordinator = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get(
        "coordinator"
    )
    data = getattr(coordinator, "data", None) or {}
    for device in data.get("devices", []):
        # Only act on a definite answer.  Deleting a registry row throws away the
        # user's history, so "we could not read the module list this time" must
        # not be treated the same as "this feeder has no MCU".
        if not firmware.reports_ota_modules(coordinator, device.id):
            continue
        if not firmware.has_ota_module(coordinator, device, "mcu"):
            # Both the version sensor and the update entity are created only for
            # hardware that reports an MCU module, so both have to be dropped
            # for hardware that does not.
            stale_unique_ids.add(f"{device.id}_mcu_firmware_version")
            stale_unique_ids.add(f"{device.id}_mcu_firmware_update")

    for registry_entry in list(registry.entities.values()):
        if registry_entry.config_entry_id != entry.entry_id:
            continue
        if (
            registry_entry.unique_id.endswith(stale_suffixes)
            or registry_entry.unique_id in stale_unique_ids
            # Per-meal sensors stopped being created before 1.0.0; upgrades from
            # older versions still carry them as unavailable "Meal" entities.
            # Scheduled meals are exposed through the meal calendar instead.
            or registry_entry.unique_id.startswith("meal_")
        ):
            _LOGGER.debug("Removing stale entity %s", registry_entry.entity_id)
            registry.async_remove(registry_entry.entity_id)


GONE_ISSUE_PREFIX = "device_gone_"


@callback
def _async_check_gone_devices(
    hass: HomeAssistant, entry: ConfigEntry, coordinator: PhilipsPetsSeriesDataUpdateCoordinator
) -> None:
    """Raise a repair issue for each feeder that the account no longer lists.

    A feeder that moves to the HomeID app, or is paired again, comes back under
    a new device id. The issue offers to move the old entities to the new
    device, or to remove the old device. It goes away by itself when the old
    device id comes back.
    """
    data = coordinator.data or {}
    if not coordinator.last_update_success or not data.get("devices_complete"):
        return
    current = {str(device.id): device for device in data.get("devices", [])}
    device_registry = dr.async_get(hass)
    registered: dict[str, dr.DeviceEntry] = {}
    for device_entry in dr.async_entries_for_config_entry(device_registry, entry.entry_id):
        philips_id = migration.philips_device_id(device_entry.identifiers, DOMAIN)
        if philips_id is not None:
            registered[philips_id] = device_entry

    wanted: set[str] = set()
    for philips_id, device_entry in registered.items():
        if philips_id in current:
            continue
        issue_id = f"{GONE_ISSUE_PREFIX}{device_entry.id}"
        wanted.add(issue_id)
        replacements = migration.candidates(
            device_entry.model, current.values(), set(registered)
        )
        ir.async_create_issue(
            hass,
            DOMAIN,
            issue_id,
            is_fixable=True,
            is_persistent=False,
            severity=ir.IssueSeverity.WARNING,
            translation_key="device_moved" if replacements else "device_removed",
            translation_placeholders={
                "name": device_entry.name_by_user or device_entry.name or philips_id,
                "model": device_entry.model or "",
            },
            data={"entry_id": entry.entry_id, "device_id": device_entry.id},
        )

    # Drop the issues of devices that came back or that the user removed.
    for (domain, issue_id), issue in list(ir.async_get(hass).issues.items()):
        if (
            domain == DOMAIN
            and issue_id.startswith(GONE_ISSUE_PREFIX)
            and issue_id not in wanted
            and (issue.data or {}).get("entry_id") == entry.entry_id
        ):
            ir.async_delete_issue(hass, DOMAIN, issue_id)


async def async_remove_config_entry_device(
    hass: HomeAssistant, entry: ConfigEntry, device_entry: dr.DeviceEntry
) -> bool:
    """Let the user delete a feeder or home that the account no longer lists."""
    coordinator = (hass.data.get(DOMAIN, {}).get(entry.entry_id) or {}).get("coordinator")
    data = getattr(coordinator, "data", None) or {}
    if not data.get("devices_complete"):
        # The device lists of this update are not complete, so "not listed"
        # can be a read error.
        return False
    listed = {str(device.id) for device in data.get("devices", [])}
    listed |= {f"{migration.HOME_PREFIX}{home.id}" for home in data.get("homes", [])}
    if any(value in listed for value in migration.domain_ids(device_entry.identifiers, DOMAIN)):
        return False
    philips_id = migration.philips_device_id(device_entry.identifiers, DOMAIN)
    if philips_id is not None and coordinator is not None:
        await coordinator.async_forget_meals(philips_id)
    return True


async def _async_update_listener(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Reload the entry when it holds settings that are not in use yet."""
    loaded_entry = hass.data.get(DOMAIN, {}).get(entry.entry_id)
    if loaded_entry is None:
        # The entry is being unloaded. Its next setup reads the entry as it is.
        return
    if not loaded_entry["settings_in_use"].differs_from(entry.data, entry.options):
        return
    await hass.config_entries.async_reload(entry.entry_id)


async def async_unload_entry(hass: HomeAssistant, entry: ConfigEntry) -> bool:
    """Unload a config entry."""
    if unload_ok := await hass.config_entries.async_unload_platforms(entry, PLATFORMS):
        entry_data = hass.data[DOMAIN][entry.entry_id]
        bridge = entry_data.get("bridge")
        if bridge is not None:
            await bridge.async_stop()
        beacons = entry_data.get("beacons")
        if beacons is not None:
            beacons.async_stop()
        skips = entry_data.get("skips")
        if skips is not None:
            if entry.disabled_by is not None:
                await skips.async_release()
            await skips.async_stop()
        client = entry_data["client"]
        await client.close()
        hass.data[DOMAIN].pop(entry.entry_id)
        global_keys = {"services_registered", "frontend_registered"}
        if not any(key not in global_keys for key in hass.data[DOMAIN]):
            # Last entry gone: drop the global registration flags.  The Lovelace
            # resource is deliberately left in place -- removing the integration
            # is what should remove the cards, not reloading it.
            for key in global_keys:
                hass.data[DOMAIN].pop(key, None)

    return unload_ok


async def async_remove_entry(hass: HomeAssistant, entry: ConfigEntry) -> None:
    """Remove the entry's saved meals, and the cards' Lovelace resource with the last entry."""
    await async_release_removed_entry(hass, entry)
    await Store(hass, 1, f"{DOMAIN}.meal_schedules.{entry.entry_id}").async_remove()
    if any(
        other.entry_id != entry.entry_id
        for other in hass.config_entries.async_entries(DOMAIN)
    ):
        return
    integration = await async_get_integration(hass, DOMAIN)
    await JSModuleRegistration(hass, str(integration.version)).async_unregister()
