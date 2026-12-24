"""A former camera address keeps working after a feeder got a new device id."""

from homeassistant.data_entry_flow import FlowResultType
from homeassistant.helpers import issue_registry as ir
from test_meal_skip_ha import DOMAIN, _environment, cloud, entry  # noqa: F401

from custom_components.philips_pet_series import repairs
from custom_components.philips_pet_series.bridge import PhilipsCameraBridgeManager

OLD_PATH = "/philips-pet-01k2s0aaaaaaaaaaaaaaaaaaaa"
REQUEST = f"12:00:00 ERR Camera not found for path {OLD_PATH}"


def report_request(hass, entry):
    """Let the bridge log a request for the former address, and return the issue."""
    loaded = hass.data[DOMAIN][entry.entry_id]
    manager = PhilipsCameraBridgeManager(hass, entry, loaded["client"], loaded["coordinator"])
    manager._report_outdated_address("feeder1", REQUEST)
    return ir.async_get(hass).async_get_issue(DOMAIN, "camera_address_changed_feeder1")


async def start_flow(hass, issue):
    flow = await repairs.async_create_fix_flow(hass, issue.issue_id, issue.data)
    flow.hass, flow.issue_id = hass, issue.issue_id
    return flow


async def test_the_repair_keeps_the_old_address(hass, entry, cloud):
    issue = report_request(hass, entry)
    assert issue.is_fixable
    flow = await start_flow(hass, issue)
    form = await flow.async_step_init({})
    assert form["type"] is FlowResultType.FORM
    assert form["description_placeholders"]["old_path"] == OLD_PATH
    assert "former_camera_paths" not in entry.data

    closed = cloud.closed
    result = await flow.async_step_confirm({})
    await hass.async_block_till_done(wait_background_tasks=True)
    assert result["type"] is FlowResultType.CREATE_ENTRY
    assert entry.data["former_camera_paths"] == {"feeder1": [OLD_PATH]}
    # One reload, not a second one from the update listener.
    assert cloud.closed == closed + 1


async def test_without_an_entry_the_repair_stops(hass, entry, cloud):
    flow = await start_flow(hass, report_request(hass, entry))
    await hass.config_entries.async_remove(entry.entry_id)
    assert (await flow.async_step_confirm({}))["reason"] == "not_loaded"
