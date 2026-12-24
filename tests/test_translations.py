"""Every translated text exists in English and has the same placeholders.

A text that is not translated yet is fine: Home Assistant shows it in English.
"""

from __future__ import annotations

import json
import re
from pathlib import Path

import pytest

TRANSLATIONS = Path(__file__).parents[1] / "custom_components" / "philips_pet_series" / "translations"
ENGLISH = TRANSLATIONS / "en.json"
OTHERS = sorted(path for path in TRANSLATIONS.glob("*.json") if path != ENGLISH)


def texts(path: Path) -> dict[str, str]:
    """Return every text by its path, such as config/step/user/title."""

    def walk(node: dict, prefix: str = ""):
        for key, value in node.items():
            if isinstance(value, dict):
                yield from walk(value, f"{prefix}{key}/")
            else:
                yield prefix + key, value

    return dict(walk(json.loads(path.read_text(encoding="utf-8"))))


def placeholders(text: str) -> list[str]:
    return sorted(set(re.findall(r"\{\w+\}", text)))


@pytest.mark.parametrize("path", OTHERS, ids=lambda path: path.stem)
def test_a_translation_matches_english(path: Path) -> None:
    english, translated = texts(ENGLISH), texts(path)
    assert set(translated) <= set(english)
    assert all(translated.values())
    different = [
        key
        for key, text in translated.items()
        if placeholders(text) != placeholders(english[key])
    ]
    assert different == []
