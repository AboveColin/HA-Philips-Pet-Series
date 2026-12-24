"""Skipping meals, tested with the whole integration in a real Home Assistant.

Only the Philips cloud is simulated. These tests need Home Assistant, so they
have a CI job of their own:

    pip install -r tests_ha/requirements.txt
    python -m pytest tests_ha --asyncio-mode=auto
"""

import asyncio
import json
from dataclasses import replace
from datetime import timedelta
from types import SimpleNamespace
from unittest.mock import AsyncMock, patch

import pytest
from homeassistant.config_entries import ConfigEntryDisabler
from homeassistant.exceptions import HomeAssistantError
from homeassistant.helpers import entity_registry as er
from homeassistant.helpers import issue_registry as ir
from homeassistant.util import dt as dt_util
from petsseries import PetsSeriesClient
from petsseries.models import Device, Home, Meal
from pytest_homeassistant_custom_component.common import (
    MockConfigEntry,
    async_fire_time_changed,
)

# Before any fixture: the test plugin brings a custom_components package of its
# own, which hides this one if it is imported first.
import custom_components.philips_pet_series  # noqa: F401

DOMAIN = "philips_pet_series"
PKG = "custom_components.philips_pet_series"
STORE = f"{DOMAIN}.meal_skips.entry1"
START = "2026-12-12 15:00:00+01:00"


class Cloud:
    """The Philips and Tuya cloud, as far as this feature uses it."""

    def __init__(self):
        self.home = Home("h1", "Home", False, 1, "", 0)
        self.device = Device("feeder1", "Feeder", product_ctn="PAW5320")
        self.meals = {
            i: Meal(i, "Meal", 2, t, [1, 2, 3, 4, 5, 6, 7], "feeder1", True, "u")
            for i, t in (("a", "19:04"), ("b", "22:04"), ("c", "23:04"))
        }
        self.writes = []
        self.fed = []
        self.write_error = self.read_error = self.feed_error = self.login_error = None
        # A write that works although its answer gets lost.
        self.lost_answer = False
        self.online = True
        # Portions sent by the two entities that feed at once.
        self.dispensed = []
        self.dispense_error = None
        self.extra_devices = []
        self.closed = 0

    def amounts(self):
        return [meal.portion_amount for meal in self.meals.values()]

    def off(self):
        return [i for i, meal in self.meals.items() if not meal.enabled]


class FakeClient:
    def __init__(self, cloud):
        self.cloud = cloud
        self.auth = SimpleNamespace(id_token="t", access_token="a")
        self.tuya_client = None
        self.session = None
        self.meals = self.events = self.homes_manager = self
        self.devices_manager = self.discovery_manager = self
        self.client = self

    async def initialize(self):
        if self.cloud.login_error:
            raise self.cloud.login_error

    async def close(self):
        self.cloud.closed += 1

    async def get_homes(self):
        return [self.cloud.home]

    async def get_devices(self, home):
        return [self.cloud.device, *self.cloud.extra_devices]

    async def get_meals(self, home):
        if self.cloud.read_error:
            raise self.cloud.read_error
        return [replace(meal) for meal in self.cloud.meals.values()]

    async def set_meal_enabled(self, home, meal_id, enabled):
        self.cloud.writes.append((meal_id, enabled))
        if self.cloud.write_error:
            raise self.cloud.write_error
        if meal_id not in self.cloud.meals:
            raise RuntimeError("404")
        self.cloud.meals[meal_id].enabled = enabled
        if self.cloud.lost_answer:
            raise TimeoutError
        return True

    async def update_meal(self, home, meal):
        self.cloud.writes.append((meal.id, meal.portion_amount))
        if self.cloud.write_error:
            raise self.cloud.write_error
        # The server leaves "enabled" alone. Checked against the real one.
        enabled = self.cloud.meals[meal.id].enabled
        self.cloud.meals[meal.id] = replace(meal, enabled=enabled)
        if self.cloud.lost_answer:
            raise TimeoutError
        return meal

    async def get_cloud_device_definition(self, device_id):
        return {"isOnline": self.cloud.online}

    async def tuya_session(self, device_id):
        return SimpleNamespace(client=self)

    async def publish_cloud_dps_once(self, device_id, dps):
        # The library's own code, so its reading of errors is tested too.
        return await PetsSeriesClient.publish_cloud_dps_once(self, device_id, dps)

    async def create_meal(self, home, meal):
        if self.cloud.write_error:
            raise self.cloud.write_error
        new = replace(meal, id=f"new{len(self.cloud.meals)}", enabled=True)
        self.cloud.meals[new.id] = new
        return new

    async def delete_meal(self, home, meal_id):
        if self.cloud.write_error:
            raise self.cloud.write_error
        del self.cloud.meals[meal_id]
        return True

    async def _call(self, action, payload, *, version="1.0"):
        # What the cloud knows at the moment the food drops.
        self.cloud.fed.append((json.loads(payload["dps"]), self.cloud.off()))
        if self.cloud.feed_error:
            raise self.cloud.feed_error
        return {"success": True}

    async def get_events(self, *args, **kwargs):
        return []

    async def get_settings(self, *args):
        return {}

    async def get_cloud_device_status(self, device_id):
        return {"201": 0}

    async def publish_cloud_dps(self, device_id, dps):
        if self.cloud.dispense_error:
            raise self.cloud.dispense_error
        self.cloud.dispensed.append((device_id, dps))
        return True

    def __getattr__(self, name):
        if name.startswith("get_"):
            return AsyncMock(return_value=[])
        raise AttributeError(name)


@pytest.fixture(autouse=True)
def _environment(enable_custom_integrations):
    quiet = AsyncMock()
    quiet.listening = quiet.any_seen = False
    quiet.async_stop = AsyncMock()
    with (
        patch(f"{PKG}.PhilipsCameraBridgeManager", return_value=quiet),
        patch(f"{PKG}.BeaconListener") as beacons,
        patch(f"{PKG}._async_setup_frontend", AsyncMock()),
        patch(f"{PKG}.JSModuleRegistration") as cards,
        patch(f"{PKG}.camera.async_setup_entry", AsyncMock()),
        patch(f"{PKG}.image.async_setup_entry", AsyncMock()),
        patch(f"{PKG}.skip_manager.ATTEMPT_PAUSE", 0),
    ):
        beacons.return_value = SimpleNamespace(
            async_start=AsyncMock(), async_stop=lambda: None, listening=False, any_seen=False
        )
        cards.return_value.async_unregister = AsyncMock()
        yield


@pytest.fixture
def cloud():
    cloud = Cloud()
    with (
        patch(f"{PKG}.PetsSeriesClient", side_effect=lambda **kw: FakeClient(cloud)),
        patch(f"{PKG}.skip_manager.PetsSeriesClient", side_effect=lambda **kw: FakeClient(cloud)),
        patch(f"{PKG}.PhilipsPetsSeriesDataUpdateCoordinator.delay_between_calls", 0, create=True),
        patch("asyncio.sleep", _no_sleep),
    ):
        yield cloud


_sleep = asyncio.sleep


async def _no_sleep(_seconds, *args):
    await _sleep(0)


@pytest.fixture
async def entry(hass, cloud, freezer):
    await hass.config.async_set_time_zone("Europe/Berlin")
    freezer.move_to(START)
    entry = MockConfigEntry(
        domain=DOMAIN, entry_id="entry1", version=4,
        data={"access_token": "a", "refresh_token": "r", "id_token": "t"},
        # Off by default. Most tests here are about what it does when it is on.
        options={"deduct_dispensed": True},
    )
    entry.add_to_hass(hass)
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    return entry


def eid(hass, domain, suffix):
    found = er.async_get(hass).async_get_entity_id(domain, DOMAIN, f"feeder1_{suffix}")
    assert found, suffix
    return found


async def switch(hass, meal_id, on=True):
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off",
        {"entity_id": eid(hass, "switch", f"skip_meal_{meal_id}")}, blocking=True,
    )


async def press(hass, name):
    await hass.services.async_call(
        "button", "press", {"entity_id": eid(hass, "button", f"{name}_button")}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def advance(hass, freezer, **delta):
    """Let time pass in steps of a minute, as the manager sees it."""
    end = dt_util.utcnow() + timedelta(**delta)
    while dt_util.utcnow() < end:
        freezer.tick(60)
        async_fire_time_changed(hass, dt_util.utcnow())
        await hass.async_block_till_done(wait_background_tasks=True)


def state(hass, meal_id):
    return hass.states.get(eid(hass, "switch", f"skip_meal_{meal_id}"))


def alarm(hass):
    return hass.states.get(eid(hass, "binary_sensor", "meal_still_off"))


def notes(hass):
    return [n["message"] for n in hass.data.get("persistent_notification", {}).values()]


async def test_one_switch_per_meal_named_by_time(hass, entry, cloud):
    assert [state(hass, i).state for i in "abc"] == ["off"] * 3
    assert state(hass, "a").name.endswith("Skip meal 19:04")
    assert alarm(hass).state == "off"
    assert cloud.writes == []


async def test_skip_once_and_come_back(hass, entry, cloud, freezer, hass_storage):
    await switch(hass, "a")
    assert cloud.off() == ["a"]
    assert state(hass, "a").state == "on"
    assert hass_storage[STORE]["data"][0]["meal_id"] == "a"

    await advance(hass, freezer, hours=4, minutes=8)  # 19:08
    assert cloud.off() == ["a"]
    await advance(hass, freezer, minutes=3)
    assert cloud.off() == []
    assert state(hass, "a").state == "off"
    assert hass_storage[STORE]["data"] == []
    assert cloud.writes == [("a", False), ("a", True)]


async def test_unskip_by_hand(hass, entry, cloud):
    await switch(hass, "a")
    await switch(hass, "a", on=False)
    assert cloud.off() == []
    assert state(hass, "a").state == "off"


async def test_other_settings_of_the_meal_stay(hass, entry, cloud, freezer):
    before = {i: replace(meal) for i, meal in cloud.meals.items()}
    await switch(hass, "a")
    await advance(hass, freezer, hours=5)
    assert cloud.meals == before


async def test_failed_skip_is_an_error_and_leaves_the_meal_on(hass, entry, cloud):
    cloud.write_error = RuntimeError("500")
    with pytest.raises(HomeAssistantError, match="not skipped"):
        await switch(hass, "a")
    assert [w for w in cloud.writes if w == ("a", False)] == [("a", False)] * 3
    assert cloud.off() == []
    assert state(hass, "a").state == "off"


async def test_a_lost_answer_is_settled_by_the_meal_list(hass, entry, cloud):
    cloud.lost_answer = True
    await switch(hass, "a")
    assert cloud.off() == ["a"]
    assert cloud.writes == [("a", False)]


async def test_skip_of_unknown_outcome_is_undone(hass, entry, cloud, freezer):
    """The write works, but nothing can be read back."""
    cloud.read_error = TimeoutError()
    with pytest.raises(HomeAssistantError):
        await switch(hass, "a")
    cloud.read_error = None
    await advance(hass, freezer, minutes=7)
    assert cloud.off() == []
    assert state(hass, "a").state == "off"


async def test_too_late_to_skip(hass, entry, cloud, freezer):
    freezer.move_to("2026-12-12 19:03:05+01:00")
    with pytest.raises(HomeAssistantError, match="too late"):
        await switch(hass, "a")
    assert cloud.writes == []


async def test_skip_one_minute_before(hass, entry, cloud, freezer):
    freezer.move_to("2026-12-12 19:03:00+01:00")
    await switch(hass, "a")
    assert cloud.off() == ["a"]


async def test_a_slow_cloud_cannot_switch_off_at_the_last_second(hass, entry, cloud, freezer):
    """The first attempts hang. A later one would work, but too late."""
    freezer.move_to("2026-12-12 19:03:00+01:00")
    written_at = []

    async def slow(self, home, meal_id, enabled):
        if not enabled:
            freezer.tick(9)
            for _ in range(5):
                await _sleep(0)
            written_at.append(dt_util.utcnow())
            raise TimeoutError
        return True

    with (
        patch.object(FakeClient, "set_meal_enabled", slow),
        patch(f"{PKG}.skip_manager.ATTEMPTS", 9),
        patch(f"{PKG}.skip_manager.async_set_enabled.__defaults__", (9,)),
        pytest.raises(HomeAssistantError, match="not skipped"),
    ):
        await press(hass, "feed_ahead")
    last_call = dt_util.parse_datetime("2026-12-12 19:03:30+01:00")
    assert written_at and max(written_at) <= last_call
    assert cloud.fed == []
    assert cloud.off() == []


async def test_restart_while_skipped(hass, entry, cloud, freezer):
    await switch(hass, "a")
    assert await hass.config_entries.async_unload(entry.entry_id)
    assert cloud.off() == ["a"]
    freezer.move_to("2026-12-14 08:00:00+01:00")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.off() == []


async def test_restart_before_the_meal_keeps_the_skip(hass, entry, cloud, freezer):
    await switch(hass, "a")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.off() == ["a"]
    assert state(hass, "a").state == "on"


async def test_alarm_when_the_meal_stays_off(hass, entry, cloud, freezer):
    await switch(hass, "a")
    cloud.write_error = cloud.read_error = OSError("down")
    await advance(hass, freezer, hours=4, minutes=11)
    assert alarm(hass).state == "off"
    await advance(hass, freezer, minutes=12)
    assert alarm(hass).state == "on"
    assert alarm(hass).attributes["meals"] == ["19:04"]
    issue = ir.async_get(hass).async_get_issue(DOMAIN, "meal_still_off_entry1")
    assert issue.translation_placeholders == {"meals": "19:04"}

    cloud.write_error = cloud.read_error = None
    await advance(hass, freezer, minutes=6)
    assert cloud.off() == []
    assert alarm(hass).state == "off"
    assert ir.async_get(hass).async_get_issue(DOMAIN, "meal_still_off_entry1") is None


async def test_alarm_works_while_every_poll_fails(hass, entry, cloud, freezer):
    await switch(hass, "a")
    with patch.object(FakeClient, "get_homes", side_effect=OSError("down")):
        cloud.write_error = cloud.read_error = OSError("down")
        await advance(hass, freezer, hours=4, minutes=25)
        assert state(hass, "a").state == "unavailable"
        assert alarm(hass).state == "on"


async def test_feed_ahead(hass, entry, cloud, freezer):
    await press(hass, "feed_ahead")
    # Fed once, two portions, with the next meal already off.
    assert cloud.fed == [({"201": 2}, ["a"])]
    assert cloud.off() == ["a"]
    await advance(hass, freezer, hours=4, minutes=11)
    assert cloud.off() == []
    assert len(cloud.fed) == 1


async def test_feed_ahead_pressed_twice_feeds_once(hass, entry, cloud, freezer):
    results = await asyncio.gather(
        press(hass, "feed_ahead"), press(hass, "feed_ahead"), return_exceptions=True
    )
    assert sum(isinstance(r, HomeAssistantError) for r in results) == 1
    assert len(cloud.fed) == 1
    assert cloud.off() == ["a"]


async def test_no_food_when_the_skip_fails(hass, entry, cloud):
    cloud.write_error = RuntimeError("500")
    with pytest.raises(HomeAssistantError):
        await press(hass, "feed_ahead")
    assert cloud.fed == []
    assert cloud.off() == []


async def test_no_food_when_the_feeder_is_offline(hass, entry, cloud):
    cloud.online = False
    with pytest.raises(HomeAssistantError, match="offline"):
        await press(hass, "feed_ahead")
    assert cloud.fed == cloud.writes == []


async def test_refused_feeding_keeps_the_meal(hass, entry, cloud):
    cloud.feed_error = RuntimeError("DEVICE_ERROR")
    with pytest.raises(HomeAssistantError, match="Nothing was fed"):
        await press(hass, "feed_ahead")
    assert cloud.off() == []
    assert notes(hass) == []


async def test_unclear_feeding_is_sent_once_keeps_the_meal_and_warns(hass, entry, cloud):
    cloud.feed_error = TimeoutError()
    with pytest.raises(HomeAssistantError, match="unknown whether"):
        await press(hass, "feed_ahead")
    assert len(cloud.fed) == 1
    assert cloud.off() == []
    assert "Check the bowl" in notes(hass)[0]


async def test_failed_feeding_does_not_promise_a_meal_that_is_off(hass, entry, cloud, freezer):
    async def feed_then_down(self, *args, **kwargs):
        cloud.write_error = cloud.read_error = OSError("down")
        raise RuntimeError("DEVICE_ERROR")

    with (
        patch.object(FakeClient, "_call", feed_then_down),
        pytest.raises(HomeAssistantError, match="not certain that the meal"),
    ):
        await press(hass, "feed_ahead")
    cloud.write_error = cloud.read_error = None
    await advance(hass, freezer, minutes=6)
    assert cloud.off() == []


async def test_crash_between_skip_and_food_serves_the_meal(hass, entry, cloud, hass_storage):
    saved = []
    original = FakeClient._call

    async def look(self, *args, **kwargs):
        saved.extend(hass_storage[STORE]["data"])
        return await original(self, *args, **kwargs)

    with patch.object(FakeClient, "_call", look):
        await press(hass, "feed_ahead")
    # What a restart would find at that moment: due long before the meal.
    assert saved[0]["due_at"] < saved[0]["skip_at"]


async def test_manually_fed_skips_without_food(hass, entry, cloud, freezer):
    await press(hass, "manual_fed")
    with pytest.raises(HomeAssistantError, match="Wait"):
        await press(hass, "manual_fed")
    assert cloud.off() == ["a"]
    assert cloud.fed == []
    await advance(hass, freezer, minutes=2)
    await press(hass, "manual_fed")
    assert cloud.off() == ["a", "b"]


async def test_meal_switched_off_in_the_app_is_left_alone(hass, entry, cloud, freezer):
    cloud.meals["b"].enabled = False
    await advance(hass, freezer, hours=26)
    assert cloud.off() == ["b"]
    assert state(hass, "b").attributes["off_in_app"] is True
    with pytest.raises(HomeAssistantError, match="already switched off"):
        await switch(hass, "b")
    assert cloud.writes == []


async def test_reset_switches_everything_on(hass, entry, cloud, freezer):
    cloud.meals["b"].enabled = False
    await switch(hass, "a")
    await press(hass, "reset_meals")
    assert cloud.off() == []
    assert state(hass, "a").state == "off"


async def test_reset_names_what_is_still_off(hass, entry, cloud):
    cloud.meals["b"].enabled = False
    cloud.write_error = RuntimeError("500")
    with pytest.raises(HomeAssistantError, match="22:04"):
        await press(hass, "reset_meals")


async def test_the_app_overrules_a_skip(hass, entry, cloud, freezer):
    await switch(hass, "a")
    cloud.meals["a"].enabled = True
    await advance(hass, freezer, minutes=6)
    assert state(hass, "a").state == "off"
    assert cloud.off() == []


async def test_an_unanswered_check_waits_for_the_next_poll(hass, entry, cloud):
    """It once started the next check at once, without end."""
    await switch(hass, "a")
    reads = 0

    async def poll_then_down(self, home):
        nonlocal reads
        reads += 1
        # The limit only ends the test when the loop is back.
        if 1 < reads < 50:
            raise OSError("down")
        return [replace(meal, enabled=True) for meal in cloud.meals.values()]

    with patch.object(FakeClient, "get_meals", poll_then_down):
        await hass.data[DOMAIN][entry.entry_id]["coordinator"].async_refresh()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert reads == 2
    assert state(hass, "a").state == "on"


async def test_deleted_meal_ends_the_skip_and_its_switch(hass, entry, cloud, freezer, hass_storage):
    await switch(hass, "a")
    entity_id = eid(hass, "switch", "skip_meal_a")
    del cloud.meals["a"]
    await advance(hass, freezer, minutes=6)
    assert hass_storage[STORE]["data"] == []
    assert hass.states.get(entity_id) is None


async def test_unreadable_meal_list_is_not_deletion(hass, entry, cloud, freezer, hass_storage):
    await switch(hass, "a")
    cloud.read_error = OSError("down")
    await advance(hass, freezer, minutes=11)
    assert len(hass_storage[STORE]["data"]) == 1
    eid(hass, "switch", "skip_meal_a")
    cloud.read_error = None
    await advance(hass, freezer, minutes=6)
    assert state(hass, "a").state == "on"


async def test_new_meal_gets_a_switch(hass, entry, cloud, freezer):
    cloud.meals["d"] = replace(cloud.meals["a"], id="d", feed_time="06:30")
    await advance(hass, freezer, minutes=6)
    assert state(hass, "d").name.endswith("06:30")


async def test_saved_schedule_keeps_a_skipped_meal_on(hass, entry, cloud, freezer, hass_storage):
    await switch(hass, "a")
    await advance(hass, freezer, minutes=6)
    saved = hass_storage[f"{DOMAIN}.meal_schedules.entry1"]["data"]["feeder1"]["meals"]
    assert all(record["enabled"] for record in saved)


async def test_disabling_the_integration_switches_meals_on(hass, entry, cloud):
    await switch(hass, "a")
    await hass.config_entries.async_set_disabled_by(entry.entry_id, ConfigEntryDisabler.USER)
    assert cloud.off() == []


async def test_removing_the_integration_switches_meals_on(hass, entry, cloud, hass_storage):
    await switch(hass, "a")
    await hass.config_entries.async_remove(entry.entry_id)
    assert cloud.off() == []
    assert STORE not in hass_storage


async def test_removing_without_internet_says_what_is_off(hass, entry, cloud):
    await switch(hass, "a")
    cloud.login_error = OSError("down")
    await hass.config_entries.async_remove(entry.entry_id)
    assert "19:04" in notes(hass)[0]


async def test_yesterdays_skip_in_winter_time_change(hass, entry, cloud, freezer):
    """02:30 exists twice on 25 October. The meal comes back all the same."""
    cloud.meals["a"].feed_time = "02:30"
    freezer.move_to("2026-10-24 20:00:00+02:00")
    async_fire_time_changed(hass, dt_util.utcnow())
    await hass.config_entries.async_reload(entry.entry_id)
    await switch(hass, "a")
    freezer.move_to("2026-10-25 04:00:00+01:00")
    await advance(hass, freezer, minutes=1)
    assert cloud.off() == []


async def test_one_portion_given(hass, entry, cloud, freezer, hass_storage):
    before = {i: replace(meal) for i, meal in cloud.meals.items()}
    await press(hass, "portion_given")
    assert cloud.amounts() == [1, 2, 2]
    assert cloud.off() == cloud.fed == []
    assert state(hass, "a").state == "off"
    assert state(hass, "a").attributes["portions"] == 1
    assert state(hass, "a").attributes["usual_portions"] == 2
    assert hass.states.get(eid(hass, "sensor", "next_meal")).attributes["portions"] == 1

    await advance(hass, freezer, hours=4, minutes=8)
    assert cloud.amounts() == [1, 2, 2]
    await advance(hass, freezer, minutes=3)
    assert cloud.meals == before
    assert state(hass, "a").attributes["usual_portions"] is None
    assert hass_storage[STORE]["data"] == []


async def test_all_portions_given_skips_the_meal(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    await press(hass, "portion_given")
    assert cloud.off() == ["a"]
    assert state(hass, "a").state == "on"
    await advance(hass, freezer, hours=5)
    assert cloud.off() == []
    assert cloud.amounts() == [2, 2, 2]


async def test_three_presses_at_once_count_three_times(hass, entry, cloud, freezer):
    cloud.meals["a"].portion_amount = 4
    await asyncio.gather(*(press(hass, "portion_given") for _ in range(3)))
    assert cloud.amounts() == [1, 2, 2]
    await advance(hass, freezer, hours=5)
    assert cloud.amounts() == [4, 2, 2]


async def test_a_count_changed_in_the_app_a_moment_ago_is_the_base(hass, entry, cloud, freezer):
    """The poll still has 2. Putting back 2 would undo the user's 4."""
    cloud.meals["a"].portion_amount = 4
    await press(hass, "portion_given")
    assert cloud.amounts() == [3, 2, 2]
    await advance(hass, freezer, hours=5)
    assert cloud.amounts() == [4, 2, 2]


async def test_a_count_changed_in_the_app_later_stays(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    cloud.meals["a"].portion_amount = 5
    await advance(hass, freezer, hours=5)
    assert cloud.amounts() == [5, 2, 2]


async def test_a_time_changed_in_the_app_stays(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    cloud.meals["a"].feed_time = "18:50"
    await advance(hass, freezer, hours=5)
    assert cloud.amounts() == [2, 2, 2]
    assert cloud.meals["a"].feed_time == "18:50"


async def test_lowered_then_switched_off_in_the_app_stays_off(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    cloud.meals["a"].enabled = False
    await advance(hass, freezer, hours=5)
    assert cloud.off() == ["a"]
    assert cloud.amounts() == [2, 2, 2]


async def test_failed_lowering_leaves_the_full_meal(hass, entry, cloud):
    cloud.write_error = RuntimeError("500")
    with pytest.raises(HomeAssistantError, match="not changed"):
        await press(hass, "portion_given")
    assert cloud.amounts() == [2, 2, 2]


async def test_failed_second_lowering_puts_the_full_meal_back(hass, entry, cloud, freezer):
    cloud.meals["a"].portion_amount = 3
    await press(hass, "portion_given")
    cloud.write_error = RuntimeError("500")
    with pytest.raises(HomeAssistantError, match="not changed"):
        await press(hass, "portion_given")
    cloud.write_error = None
    await advance(hass, freezer, minutes=7)
    assert cloud.amounts() == [3, 2, 2]


async def test_lowering_with_a_lost_answer_is_settled_by_the_list(hass, entry, cloud):
    cloud.lost_answer = True
    await press(hass, "portion_given")
    assert cloud.amounts() == [1, 2, 2]
    assert cloud.writes == [("a", 1)]


async def test_lowered_portions_survive_a_restart(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    assert await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.amounts() == [1, 2, 2]
    assert await hass.config_entries.async_unload(entry.entry_id)
    freezer.move_to("2026-12-14 08:00:00+01:00")
    assert await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.amounts() == [2, 2, 2]


async def test_a_crash_before_the_second_write_still_knows_the_full_count(
    hass, entry, cloud, freezer, hass_storage
):
    """The disk already says 1, the server still has 2 of 3."""
    cloud.meals["a"].portion_amount = 3
    await press(hass, "portion_given")
    await hass.config_entries.async_unload(entry.entry_id)
    hass_storage[STORE]["data"][0]["lowered"] = [2, 1]
    freezer.move_to("2026-12-12 20:00:00+01:00")
    await hass.config_entries.async_setup(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.amounts() == [3, 2, 2]


async def test_alarm_when_the_portions_stay_low(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    cloud.write_error = OSError("down")
    await advance(hass, freezer, hours=4, minutes=25)
    assert alarm(hass).state == "on"
    assert alarm(hass).attributes["meals"] == ["19:04 (1 instead of 2 portions)"]
    cloud.write_error = None
    await advance(hass, freezer, minutes=6)
    assert alarm(hass).state == "off"
    assert cloud.amounts() == [2, 2, 2]


async def test_feed_ahead_after_one_portion_serves_the_rest(hass, entry, cloud, freezer):
    await press(hass, "portion_given")
    await press(hass, "feed_ahead")
    assert cloud.fed == [({"201": 1}, ["a"])]
    await advance(hass, freezer, hours=5)
    assert cloud.off() == []
    assert cloud.amounts() == [2, 2, 2]


async def test_failed_feeding_after_one_portion_gives_the_full_meal(hass, entry, cloud):
    await press(hass, "portion_given")
    cloud.feed_error = TimeoutError()
    with pytest.raises(HomeAssistantError, match="with all 2 portions"):
        await press(hass, "feed_ahead")
    assert cloud.off() == []
    assert cloud.amounts() == [2, 2, 2]


async def test_reset_and_removal_put_the_portions_back(hass, entry, cloud):
    await press(hass, "portion_given")
    await press(hass, "reset_meals")
    assert cloud.amounts() == [2, 2, 2]
    await press(hass, "portion_given")
    await hass.config_entries.async_remove(entry.entry_id)
    assert cloud.amounts() == [2, 2, 2]


async def test_saved_schedule_keeps_the_usual_portions(hass, entry, cloud, freezer, hass_storage):
    await press(hass, "portion_given")
    await advance(hass, freezer, minutes=6)
    saved = hass_storage[f"{DOMAIN}.meal_schedules.entry1"]["data"]["feeder1"]["meals"]
    assert [record["amount"] for record in saved] == [2, 2, 2]


async def dispense(hass, count):
    await hass.services.async_call(
        "number", "set_value",
        {"entity_id": eid(hass, "number", "number_feed_num"), "value": count}, blocking=True,
    )
    await hass.async_block_till_done(wait_background_tasks=True)


async def set_options(hass, entry, **values):
    """Change the option the way the user does, through the dialog."""
    flow = await hass.config_entries.options.async_init(entry.entry_id)
    defaults = flow["data_schema"]({})
    await hass.config_entries.options.async_configure(
        flow["flow_id"], {**defaults, **values}
    )
    await hass.async_block_till_done(wait_background_tasks=True)
    return defaults


async def test_feed_button_takes_one_portion_off_the_plan(hass, entry, cloud, freezer):
    await press(hass, "feed")
    assert cloud.dispensed == [("feeder1", {"201": 1.0})]
    assert cloud.amounts() == [1, 2, 2]
    await advance(hass, freezer, hours=5)
    assert cloud.amounts() == [2, 2, 2]
    assert cloud.off() == []
    assert notes(hass) == []


async def test_dispensing_more_than_the_next_meal_is_extra_food(hass, entry, cloud, freezer):
    await dispense(hass, 3)
    assert cloud.off() == ["a"]
    assert cloud.amounts() == [2, 2, 2]
    await press(hass, "feed")
    assert cloud.off() == ["a"]
    assert cloud.amounts() == [2, 2, 2]
    assert notes(hass) == []
    with pytest.raises(HomeAssistantError, match="19:04 is already skipped"):
        await press(hass, "portion_given")
    # The skipped time has passed, so the next meal is the next one again. It
    # does not matter that the skip is still waiting to be undone.
    await advance(hass, freezer, hours=4, minutes=6)
    assert cloud.off() == ["a"]
    await press(hass, "feed")
    assert cloud.amounts() == [2, 1, 2]


async def test_single_presses_stop_at_the_next_meal(hass, entry, cloud):
    for _ in range(4):
        await press(hass, "feed")
    assert len(cloud.dispensed) == 4
    assert cloud.off() == ["a"]
    assert cloud.amounts()[1:] == [2, 2]


async def test_extra_food_after_feed_ahead_leaves_the_later_meals(hass, entry, cloud):
    await press(hass, "feed_ahead")
    await press(hass, "feed")
    assert cloud.off() == ["a"]
    assert cloud.amounts() == [2, 2, 2]


async def test_a_meal_off_in_the_app_is_not_the_next_meal(hass, entry, cloud, freezer):
    cloud.meals["a"].enabled = False
    await advance(hass, freezer, minutes=6)
    await press(hass, "feed")
    assert cloud.amounts() == [2, 1, 2]


async def test_option_to_go_on_with_the_meal_after_the_next(hass, entry, cloud, freezer):
    assert (await set_options(hass, entry, deduct_beyond_next=True))["deduct_beyond_next"] is False
    await dispense(hass, 3)
    assert cloud.dispensed == [("feeder1", {"201": 3})]
    assert cloud.off() == ["a"]
    assert cloud.amounts() == [2, 1, 2]
    await press(hass, "portion_given")
    assert cloud.off() == ["a", "b"]
    await advance(hass, freezer, hours=8)
    assert cloud.off() == []
    assert cloud.amounts() == [2, 2, 2]


async def test_dispensing_more_than_the_whole_plan_ends(hass, entry, cloud):
    await set_options(hass, entry, deduct_beyond_next=True)
    await dispense(hass, 20)
    assert cloud.off() == ["a", "b", "c"]
    assert notes(hass) == []


async def test_dispensing_zero_portions_changes_nothing(hass, entry, cloud):
    await dispense(hass, 0)
    assert cloud.writes == []


async def test_by_default_dispensing_leaves_the_plan_alone(hass, entry, cloud):
    hass.config_entries.async_update_entry(entry, options={})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert option(hass, "deduct_dispensed") == "off"
    await press(hass, "feed")
    await dispense(hass, 2)
    assert len(cloud.dispensed) == 2
    assert cloud.writes == []


async def test_the_feed_button_does_not_wait_for_the_plan(hass, entry, cloud):
    """A button that hangs after the food is out invites a second press."""
    answer = asyncio.Event()

    async def slow(self, device):
        await answer.wait()
        return False

    with patch(f"{PKG}.skip_manager.SkipManager._is_offline", slow):
        await hass.services.async_call(
            "button", "press", {"entity_id": eid(hass, "button", "feed_button")}, blocking=True
        )
        assert len(cloud.dispensed) == 1
        assert cloud.writes == []
        answer.set()
        await hass.async_block_till_done(wait_background_tasks=True)
    assert cloud.amounts() == [1, 2, 2]


async def test_option_off_only_feeds(hass, entry, cloud):
    assert (await set_options(hass, entry, deduct_dispensed=False))["deduct_dispensed"] is True
    await press(hass, "feed")
    await dispense(hass, 2)
    assert len(cloud.dispensed) == 2
    assert cloud.writes == []
    # The button for food given by hand is the user's own decision.
    await press(hass, "portion_given")
    assert cloud.amounts() == [1, 2, 2]
    # The dialog shows the saved value and can switch it on again.
    assert (await set_options(hass, entry, deduct_dispensed=True))["deduct_dispensed"] is False
    await press(hass, "feed")
    assert cloud.off() == ["a"]


async def test_changing_the_option_keeps_a_lowered_meal(hass, entry, cloud, freezer):
    await press(hass, "feed")
    await set_options(hass, entry, deduct_dispensed=False)
    assert cloud.amounts() == [1, 2, 2]
    await advance(hass, freezer, hours=5)
    assert cloud.amounts() == [2, 2, 2]


@pytest.mark.parametrize("feed", [lambda h: press(h, "feed"), lambda h: dispense(h, 2)])
async def test_failed_dispensing_takes_nothing_off(hass, entry, cloud, feed):
    cloud.dispense_error = RuntimeError("DEVICE_ERROR")
    with pytest.raises(HomeAssistantError, match="DEVICE_ERROR"):
        await feed(hass)
    assert cloud.writes == []


@pytest.mark.parametrize("feed", [lambda h: press(h, "feed"), lambda h: dispense(h, 2)])
async def test_a_command_that_was_not_sent_takes_nothing_off(hass, entry, cloud, feed):
    with patch.object(FakeClient, "publish_cloud_dps", AsyncMock(return_value=False)):
        await feed(hass)
    assert cloud.writes == []


async def test_dispensing_while_offline_takes_nothing_off(hass, entry, cloud):
    cloud.online = False
    await press(hass, "feed")
    assert cloud.writes == []
    assert "offline" in notes(hass)[0]


async def test_failed_deduction_is_no_failed_feeding(hass, entry, cloud):
    """An error here would invite a second press, and that feeds twice."""
    cloud.write_error = RuntimeError("500")
    await press(hass, "feed")
    assert len(cloud.dispensed) == 1
    assert cloud.amounts() == [2, 2, 2]
    assert "Do not press the feed button again" in notes(hass)[0]


async def test_dispensing_right_before_the_meal_keeps_it(hass, entry, cloud, freezer):
    freezer.move_to("2026-12-12 19:03:20+01:00")
    await press(hass, "feed")
    assert cloud.writes == []
    assert "too late" in notes(hass)[0]


async def test_dispensing_without_a_schedule_is_quiet(hass, entry, cloud, freezer):
    cloud.meals.clear()
    await advance(hass, freezer, minutes=6)
    await press(hass, "feed")
    assert len(cloud.dispensed) == 1
    assert notes(hass) == []


async def test_only_the_meals_of_the_same_feeder_change(hass, entry, cloud, freezer):
    """A second feeder with an earlier meal, and a fountain."""
    cloud.extra_devices = [
        Device("feeder2", "Feeder 2", product_ctn="PAW5320"),
        Device("fountain", "Fountain", product_ctn="PAW3500"),
    ]
    cloud.meals["x"] = replace(
        cloud.meals["a"], id="x", feed_time="17:00", device_id="feeder2"
    )
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await press(hass, "feed")
    assert {i: m.portion_amount for i, m in cloud.meals.items()} == {
        "a": 1, "b": 2, "c": 2, "x": 2
    }
    unique_ids = [
        e.unique_id for e in er.async_entries_for_config_entry(er.async_get(hass), entry.entry_id)
    ]
    ours = ("skip_meal", "manual_fed", "portion_given", "reset_meals", "feed_ahead", "still_off")
    assert any("feeder2_skip_meal_x" == uid for uid in unique_ids)
    assert not [
        uid for uid in unique_ids if uid.startswith("fountain") and any(o in uid for o in ours)
    ]


async def test_the_skip_button_says_what_it_does(hass, entry):
    name = hass.states.get(eid(hass, "button", "manual_fed_button")).name
    assert name.endswith("Skip next meal")


async def test_feed_ahead_serves_a_count_changed_in_the_app_a_moment_ago(
    hass, entry, cloud, freezer
):
    cloud.meals["a"].portion_amount = 4
    await press(hass, "feed_ahead")
    assert cloud.fed == [({"201": 4}, ["a"])]
    await advance(hass, freezer, hours=5)
    assert cloud.off() == []
    assert cloud.amounts() == [4, 2, 2]


async def test_feed_button_with_a_later_meal_skipped_lowers_the_next_one(hass, entry, cloud):
    await switch(hass, "b")
    await press(hass, "feed")
    assert cloud.off() == ["b"]
    assert cloud.amounts() == [1, 2, 2]


async def test_feed_button_ignores_a_skip_of_another_feeder(hass, entry, cloud):
    cloud.extra_devices = [Device("feeder2", "Feeder 2", product_ctn="PAW5320")]
    cloud.meals["x"] = replace(cloud.meals["a"], id="x", feed_time="17:00", device_id="feeder2")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    other = er.async_get(hass).async_get_entity_id("switch", DOMAIN, "feeder2_skip_meal_x")
    await hass.services.async_call("switch", "turn_on", {"entity_id": other}, blocking=True)
    await press(hass, "feed")
    assert cloud.off() == ["x"]
    assert cloud.meals["a"].portion_amount == 1


async def flip(hass, key, on, device="feeder1"):
    entity_id = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{device}_option_{key}")
    await hass.services.async_call(
        "switch", "turn_on" if on else "turn_off", {"entity_id": entity_id}, blocking=True
    )
    await hass.async_block_till_done(wait_background_tasks=True)


def option(hass, key, device="feeder1"):
    entity_id = er.async_get(hass).async_get_entity_id("switch", DOMAIN, f"{device}_option_{key}")
    return hass.states.get(entity_id).state


async def test_option_switches_work_at_once_without_a_reload(hass, entry, cloud):
    hass.config_entries.async_update_entry(entry, options={"camera_mode": "always", "deduct_dispensed": True})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert option(hass, "deduct_dispensed") == "on"
    assert option(hass, "deduct_beyond_next") == "off"
    closed = cloud.closed

    await flip(hass, "deduct_dispensed", False)
    assert option(hass, "deduct_dispensed") == "off"
    await press(hass, "feed")
    assert cloud.writes == []

    await flip(hass, "deduct_dispensed", True)
    await flip(hass, "deduct_beyond_next", True)
    await dispense(hass, 3)
    assert cloud.off() == ["a"]
    assert cloud.amounts() == [2, 1, 2]
    assert cloud.closed == closed
    assert entry.options == {
        "camera_mode": "always", "deduct_dispensed": True, "deduct_beyond_next": True
    }


async def test_option_switches_and_dialog_show_the_same(hass, entry, cloud):
    await flip(hass, "deduct_beyond_next", True)
    defaults = await set_options(hass, entry, deduct_dispensed=False)
    assert defaults["deduct_beyond_next"] is True
    assert option(hass, "deduct_dispensed") == "off"
    assert option(hass, "deduct_beyond_next") == "on"
    # Saved, so a restart keeps it.
    assert await hass.config_entries.async_reload(entry.entry_id)
    assert option(hass, "deduct_dispensed") == "off"


async def test_option_switches_on_every_feeder_but_no_fountain(hass, entry, cloud):
    cloud.extra_devices = [
        Device("feeder2", "Feeder 2", product_ctn="PAW5320"),
        Device("fountain", "Fountain", product_ctn="PAW3500"),
    ]
    cloud.meals["x"] = replace(cloud.meals["a"], id="x", device_id="feeder2")
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    await flip(hass, "deduct_dispensed", False)
    assert option(hass, "deduct_dispensed", "feeder2") == "off"
    registry = er.async_get(hass)
    assert not registry.async_get_entity_id("switch", DOMAIN, "fountain_option_deduct_dispensed")
