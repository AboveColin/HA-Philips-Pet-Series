"""The RTSP path of a feeder's camera, and requests for a path that is gone.

The path contains the Philips device id. A feeder that moves to the HomeID app
gets a new id, so a recorder that still has the old address gets a 404.

This file imports nothing from Home Assistant, so the tests load it alone.
"""

from __future__ import annotations

import re
from collections.abc import Mapping

# The text the camera bridge logs when it answers a request with a 404. The
# path comes from any client on the network, so only a path of the form that
# this integration makes is accepted.
_UNKNOWN_PATH = re.compile(r"Camera not found for path (/philips-pet-[0-9a-z]{10,40})(?![0-9a-z-])")


def stream_path(device_id: str) -> str:
    """Return the RTSP path of a feeder's camera."""
    return f"/philips-pet-{device_id.lower()}"


def outdated_path(log_line: str, device_id: str) -> str | None:
    """Return the path of another device id that a client asked this bridge for."""
    match = _UNKNOWN_PATH.search(log_line)
    if match is None or match.group(1) == stream_path(device_id):
        return None
    return match.group(1)


def with_former_path(
    former_paths: Mapping[str, list[str]], device_id: str, path: str
) -> dict[str, list[str]]:
    """Return former_paths with one more path that leads to a device."""
    paths = [p for p in former_paths.get(device_id, []) if p != path]
    return {**former_paths, device_id: [*paths, path]}


def after_move(
    former_paths: Mapping[str, list[str]], old_id: str, new_id: str
) -> dict[str, list[str]]:
    """Return former_paths after a feeder got a new device id.

    A feeder can move more than once, so the paths of the old id move along.
    """
    result = {key: list(paths) for key, paths in former_paths.items() if key != old_id}
    for path in [*former_paths.get(old_id, []), stream_path(old_id)]:
        result = with_former_path(result, new_id, path)
    return result
