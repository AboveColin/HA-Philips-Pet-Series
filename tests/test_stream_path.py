"""A recorder that asks for a former device id is told the new address (#51)."""

import importlib.util
from pathlib import Path

import pytest

_PATH = (
    Path(__file__).parents[1] / "custom_components" / "philips_pet_series" / "stream_path.py"
)
_SPEC = importlib.util.spec_from_file_location("stream_path", _PATH)
stream_path = importlib.util.module_from_spec(_SPEC)
_SPEC.loader.exec_module(stream_path)

OLD_ID = "01k2s0aaaaaaaaaaaaaaaaaaaa"
NEW_ID = "01m5f3bbbbbbbbbbbbbbbbbbbb"
LOG = "00:40:19.427 \x1b[31mERR\x1b[0m Camera not found for path {}\x1b[0m"


def test_request_for_a_former_id_returns_the_old_path():
    line = LOG.format(f"/philips-pet-{OLD_ID}")
    assert stream_path.outdated_path(line, NEW_ID) == f"/philips-pet-{OLD_ID}"


def test_request_for_the_current_id_is_not_outdated():
    line = LOG.format(stream_path.stream_path(NEW_ID.upper()))
    assert stream_path.outdated_path(line, NEW_ID.upper()) is None


def test_a_move_takes_every_former_path_along():
    first = stream_path.after_move({}, "a", "b")
    assert first == {"b": ["/philips-pet-a"]}
    second = stream_path.after_move(first, "b", "c")
    assert second == {"c": ["/philips-pet-a", "/philips-pet-b"]}
    # The mapping that is stored in the entry is not changed in place.
    assert first == {"b": ["/philips-pet-a"]}


def test_a_path_is_kept_once():
    once = stream_path.with_former_path({"other": ["/x"]}, "b", "/philips-pet-a")
    assert stream_path.with_former_path(once, "b", "/philips-pet-a") == {
        "other": ["/x"],
        "b": ["/philips-pet-a"],
    }


@pytest.mark.parametrize(
    "line",
    [
        "New RTSP connection for camera: Feeder (id)",
        LOG.format("/admin"),
        LOG.format("/philips-pet-"),
        LOG.format("/philips-pet-[click](http://example.com)"),
        LOG.format("/philips-pet-" + "a" * 500),
    ],
)
def test_other_lines_and_foreign_paths_are_ignored(line):
    assert stream_path.outdated_path(line, NEW_ID) is None
