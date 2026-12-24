"""The actions that create, change and delete a meal."""

import pytest
import voluptuous as vol
from homeassistant.exceptions import HomeAssistantError, ServiceValidationError
from homeassistant.helpers import device_registry as dr
from petsseries.models import Device
from test_meal_skip_ha import DOMAIN, _environment, cloud, entry, switch  # noqa: F401


def registry_id(hass, philips_id="feeder1"):
    return next(
        d.id
        for d in dr.async_entries_for_config_entry(dr.async_get(hass), "entry1")
        if (DOMAIN, philips_id) in d.identifiers
    )


async def call(hass, action, **fields):
    fields.setdefault("device_id", registry_id(hass))
    await hass.services.async_call(DOMAIN, action, fields, blocking=True)
    await hass.async_block_till_done(wait_background_tasks=True)


def plan(cloud):
    return [
        (m.feed_time, m.portion_amount, m.enabled)
        for m in sorted(cloud.meals.values(), key=lambda m: m.feed_time)
    ]


BEFORE = [("19:04", 2, True), ("22:04", 2, True), ("23:04", 2, True)]


async def test_create_a_meal(hass, entry, cloud):
    await call(hass, "create_meal", time="07:30", portions=3, name="Breakfast", days=["sun", "mon"])
    assert plan(cloud) == [("07:30", 3, True), *BEFORE]
    created = cloud.meals["new3"]
    assert (created.name, created.repeat_days, created.device_id) == ("Breakfast", [1, 7], "feeder1")


async def test_create_a_meal_for_every_day_switched_off(hass, entry, cloud):
    await call(hass, "create_meal", time="07:30:00", portions=1, enabled=False)
    assert plan(cloud)[0] == ("07:30", 1, False)
    assert cloud.meals["new3"].repeat_days == [1, 2, 3, 4, 5, 6, 7]


async def test_a_new_meal_that_stays_on_is_reported(hass, entry, cloud):
    with (
        pytest.raises(HomeAssistantError, match="created, but it is still switched on"),
        pytest.MonkeyPatch.context() as patch,
    ):
        client = hass.data[DOMAIN][entry.entry_id]["client"]

        async def refuse(*args):
            raise RuntimeError("500")

        patch.setattr(client, "set_meal_enabled", refuse, raising=False)
        await call(hass, "create_meal", time="07:30", portions=1, enabled=False)


async def test_change_only_what_is_given(hass, entry, cloud):
    await call(hass, "update_meal", time="19:04", portions=5)
    assert plan(cloud) == [("19:04", 5, True), *BEFORE[1:]]
    await call(hass, "update_meal", time="19:04", new_time="18:00", days=["sat"], enabled=False)
    assert plan(cloud) == [("18:00", 5, False), *BEFORE[1:]]
    assert cloud.meals["a"].repeat_days == [6]
    assert cloud.meals["a"].name == "Meal"


async def test_a_change_in_the_app_after_the_last_poll_stays(hass, entry, cloud):
    cloud.meals["a"].portion_amount = 7
    await call(hass, "update_meal", time="19:04", new_time="18:00")
    assert plan(cloud)[0] == ("18:00", 7, True)


async def test_delete_a_meal(hass, entry, cloud):
    await call(hass, "delete_meal", time="22:04")
    assert plan(cloud) == [BEFORE[0], BEFORE[2]]


@pytest.mark.parametrize(
    ("action", "fields", "message"),
    [
        ("create_meal", {"time": "19:04", "portions": 1}, "already has a meal at 19:04"),
        ("update_meal", {"time": "19:04", "new_time": "22:04"}, "already has a meal at 22:04"),
        ("update_meal", {"time": "08:00", "portions": 1}, "Its meals are at: 19:04, 22:04, 23:04"),
        ("delete_meal", {"time": "08:00"}, "no meal at 08:00"),
        ("delete_meal", {"time": "19:04", "device_id": "x"}, "not a Philips Pet Series device"),
    ],
)
async def test_a_request_that_cannot_work_changes_nothing(hass, entry, cloud, action, fields, message):
    with pytest.raises(ServiceValidationError, match=message):
        await call(hass, action, **fields)
    assert plan(cloud) == BEFORE


@pytest.mark.parametrize(
    ("action", "fields"),
    [
        ("create_meal", {"time": "07:00", "portions": 0}),
        ("create_meal", {"time": "07:00", "portions": 21}),
        ("create_meal", {"time": "07:00", "portions": 1, "days": []}),
        ("update_meal", {"time": "19:04"}),
    ],
)
async def test_invalid_fields_are_refused(hass, entry, cloud, action, fields):
    with pytest.raises(vol.Invalid):
        await call(hass, action, **fields)
    assert plan(cloud) == BEFORE


async def test_a_skipped_meal_cannot_be_switched_until_the_skip_ends(hass, entry, cloud):
    await switch(hass, "a")
    with pytest.raises(ServiceValidationError, match="skipped once right now"):
        await call(hass, "update_meal", time="19:04", enabled=False)
    await switch(hass, "a", on=False)
    await call(hass, "update_meal", time="19:04", enabled=False)
    assert plan(cloud)[0] == ("19:04", 2, False)


async def test_a_cloud_error_is_reported(hass, entry, cloud):
    cloud.write_error = RuntimeError("500 from Philips")
    with pytest.raises(HomeAssistantError, match="500 from Philips"):
        await call(hass, "update_meal", time="19:04", portions=1)


async def test_only_the_meals_of_the_chosen_feeder(hass, entry, cloud):
    cloud.extra_devices = [Device("feeder2", "Feeder 2", product_ctn="PAW5320")]
    await hass.config_entries.async_reload(entry.entry_id)
    await hass.async_block_till_done(wait_background_tasks=True)
    second = registry_id(hass, "feeder2")
    with pytest.raises(ServiceValidationError, match="Its meals are at: none"):
        await call(hass, "delete_meal", time="19:04", device_id=second)
    await call(hass, "create_meal", time="19:04", portions=1, device_id=second)
    assert cloud.meals["new3"].device_id == "feeder2"
