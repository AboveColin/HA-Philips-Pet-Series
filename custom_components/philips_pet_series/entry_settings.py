"""Which changes to the config entry need a reload.

Home Assistant calls the update listener of an entry for every change to that
entry. The integration changes the entry itself at each token refresh, about
once an hour, to save the new tokens. The running client already holds those
tokens, and a reload at that moment restarts the camera bridge and cuts the
live stream.
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


class SettingsInUse:
    """The entry data and options that the running integration works with."""

    def __init__(self, data: Mapping[str, Any], options: Mapping[str, Any]) -> None:
        self._data = dict(data)
        self._options = dict(options)

    def record_saved_data(self, data: Mapping[str, Any]) -> None:
        """Record entry data that the running integration saved itself."""
        self._data = dict(data)

    def record_saved_options(self, options: Mapping[str, Any]) -> None:
        """Record options that are in effect already, without a reload."""
        self._options = dict(options)

    def differs_from(self, data: Mapping[str, Any], options: Mapping[str, Any]) -> bool:
        """Return whether the entry holds settings that are not in use yet."""
        return dict(data) != self._data or dict(options) != self._options
