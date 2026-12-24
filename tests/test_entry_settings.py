"""Tests for the decision to reload the entry after it changed.

A token refresh saves new tokens to the entry about once an hour. A reload at
that moment restarts the camera bridge, so only a change that the running
integration does not use yet may reload.
"""

import importlib.util
from pathlib import Path
from types import MappingProxyType

# Loaded straight from the file, for the same reason as in test_firmware.py.
_MODULE = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "philips_pet_series"
    / "entry_settings.py"
)
_spec = importlib.util.spec_from_file_location("pps_entry_settings", _MODULE)
entry_settings = importlib.util.module_from_spec(_spec)
_spec.loader.exec_module(entry_settings)

DATA = MappingProxyType(
    {"access_token": "access-1", "refresh_token": "refresh-1", "id_token": "id-1", "country": "NL"}
)
OPTIONS = MappingProxyType({"camera_mode": "on_demand"})


def test_unchanged_entry_needs_no_reload():
    settings = entry_settings.SettingsInUse(DATA, OPTIONS)

    assert not settings.differs_from(DATA, OPTIONS)


def test_tokens_saved_by_the_running_client_need_no_reload():
    settings = entry_settings.SettingsInUse(DATA, OPTIONS)
    refreshed = {**DATA, "access_token": "access-2", "refresh_token": "refresh-2"}

    settings.record_saved_data(refreshed)

    assert not settings.differs_from(MappingProxyType(refreshed), OPTIONS)


def test_changed_option_needs_a_reload():
    settings = entry_settings.SettingsInUse(DATA, OPTIONS)

    assert settings.differs_from(DATA, {"camera_mode": "always"})


def test_option_changed_after_a_token_save_needs_a_reload():
    settings = entry_settings.SettingsInUse(DATA, OPTIONS)
    refreshed = {**DATA, "access_token": "access-2", "refresh_token": "refresh-2"}
    settings.record_saved_data(refreshed)

    assert settings.differs_from(refreshed, {"camera_mode": "always"})


def test_tokens_from_a_new_sign_in_need_a_reload():
    settings = entry_settings.SettingsInUse(DATA, OPTIONS)
    signed_in_again = {**DATA, "access_token": "access-9", "refresh_token": "refresh-9"}

    assert settings.differs_from(signed_in_again, OPTIONS)


def test_an_option_that_is_in_effect_already_needs_no_reload():
    settings = entry_settings.SettingsInUse(DATA, OPTIONS)
    options = {**OPTIONS, "deduct_dispensed": False}

    settings.record_saved_options(options)

    assert not settings.differs_from(DATA, options)
    assert settings.differs_from(DATA, {**options, "camera_mode": "always"})
