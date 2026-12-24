"""Tests for the decisions behind "skip this meal once".

A wrong decision here means an animal without food or with two meals, so each
rule is checked on its own.
"""

import importlib.util
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

# Loaded straight from the file, for the same reason as in test_firmware.py.
_MODULE = (
    Path(__file__).resolve().parents[1]
    / "custom_components"
    / "philips_pet_series"
    / "meal_skip.py"
)
_spec = importlib.util.spec_from_file_location("pps_meal_skip", _MODULE)
meal_skip = importlib.util.module_from_spec(_spec)
# dataclasses looks the module up while it builds the class.
sys.modules[_spec.name] = meal_skip
_spec.loader.exec_module(meal_skip)

NOW = datetime(2026, 12, 12, 18, 0, tzinfo=timezone.utc)
MEAL_AT = NOW + timedelta(hours=1)


def skip(meal_id="m1", **changes):
    made = meal_skip.Skip(meal_id, "h1", "d1", "19:00", MEAL_AT, NOW)
    made.keep_until_served()
    for key, value in changes.items():
        setattr(made, key, value)
    return made


class TestDue:
    def test_a_meal_stays_off_until_its_time_has_passed(self):
        assert not skip().is_due(MEAL_AT)
        assert skip().is_active(MEAL_AT)

    def test_it_is_due_after_the_delay(self):
        assert skip().is_due(MEAL_AT + meal_skip.RESTORE_DELAY)
        assert not skip().is_active(MEAL_AT + meal_skip.RESTORE_DELAY)

    def test_a_skip_from_before_a_long_downtime_is_due(self):
        assert skip().is_due(MEAL_AT + timedelta(days=3))

    def test_a_skip_without_a_confirmed_feeding_is_due_at_once(self):
        # "Feed ahead" saves its skip like this until the food is out.
        assert meal_skip.Skip("m1", "h1", "d1", "19:00", MEAL_AT, NOW).is_due(NOW)

    def test_ending_a_skip_makes_it_due_even_while_it_waits_to_retry(self):
        ended = skip(next_try=NOW + timedelta(hours=1))
        ended.end(NOW)
        assert ended.is_due(NOW)


class TestFailures:
    def test_a_failure_waits_before_the_next_try(self):
        failed = skip(due_at=NOW)
        failed.record_failure(NOW)
        assert not failed.is_due(NOW + timedelta(minutes=1))
        assert failed.is_due(NOW + meal_skip.RETRY_INTERVAL)

    def test_the_user_is_told_after_the_third_failure(self):
        failed = skip(due_at=NOW)
        for _ in range(2):
            failed.record_failure(NOW)
        assert not failed.needs_alert
        failed.record_failure(NOW)
        assert failed.needs_alert

    def test_it_never_gives_up(self):
        failed = skip(due_at=NOW)
        for _ in range(500):
            failed.record_failure(NOW)
        assert failed.is_due(NOW + meal_skip.RETRY_INTERVAL)


class TestTooLate:
    def test_a_meal_about_to_start_cannot_be_skipped(self):
        assert meal_skip.too_late(NOW + timedelta(seconds=59), NOW)

    def test_a_meal_with_enough_lead_can(self):
        assert not meal_skip.too_late(NOW + timedelta(minutes=1), NOW)


class TestSuspects:
    def test_a_meal_that_is_off_as_planned_is_fine(self):
        assert meal_skip.suspects([skip()], {"m1": (False, 2)}, True, NOW) == []

    def test_a_meal_that_is_on_is_checked(self):
        assert len(meal_skip.suspects([skip()], {"m1": (True, 2)}, True, NOW)) == 1

    def test_a_meal_missing_from_a_complete_list_is_checked(self):
        assert len(meal_skip.suspects([skip()], {}, True, NOW)) == 1

    def test_an_unreadable_list_never_means_deleted(self):
        assert meal_skip.suspects([skip()], {}, False, NOW) == []

    def test_a_meal_that_is_due_is_left_to_the_restore(self):
        assert meal_skip.suspects([skip(due_at=NOW)], {"m1": (True, 2)}, True, NOW) == []


class TestLoweredPortions:
    def lowered(self, **changes):
        return skip(**{"off": False, "original": 3, "lowered": [2, 1], **changes})

    def test_the_lowered_count_is_as_planned(self):
        assert meal_skip.suspects([self.lowered()], {"m1": (True, 1)}, True, NOW) == []

    def test_another_count_is_checked(self):
        for amount in (2, 3, 4, None):
            assert meal_skip.suspects([self.lowered()], {"m1": (True, amount)}, True, NOW)

    def test_switched_off_in_the_app_is_left_to_the_user(self):
        assert meal_skip.suspects([self.lowered()], {"m1": (False, 1)}, True, NOW) == []

    def test_the_message_names_both_counts(self):
        assert self.lowered().describe() == "19:00 (1 instead of 3 portions)"
        assert self.lowered(off=True).describe() == "19:00"


class TestStorage:
    def test_lowered_portions_survive_json(self):
        saved = skip(off=False, original=3, lowered=[2, 1])
        assert meal_skip.load(json.loads(json.dumps(meal_skip.dump([saved])))) == ([saved], [])

    def test_a_record_of_the_first_version_is_a_switched_off_meal(self):
        record = meal_skip.dump([skip()])[0]
        for key in ("off", "original", "lowered"):
            del record[key]
        assert meal_skip.load([record]) == ([skip()], [])

    def test_lowered_portions_without_the_old_count_are_reported(self):
        record = meal_skip.dump([skip(off=False, original=None, lowered=[1])])[0]
        assert meal_skip.load([record]) == ([], [record])

    def test_a_skip_survives_json(self):
        saved = skip(failures=2, next_try=NOW)
        records = json.loads(json.dumps(meal_skip.dump([saved, skip("m2")])))
        assert meal_skip.load(records) == ([saved, skip("m2")], [])

    def test_no_file_is_no_skips(self):
        assert meal_skip.load(None) == ([], [])

    def test_an_unreadable_record_is_reported_and_the_rest_is_kept(self):
        broken = {"meal_id": "m2"}
        skips, unreadable = meal_skip.load([*meal_skip.dump([skip()]), broken, "x"])
        assert [s.meal_id for s in skips] == ["m1"]
        assert unreadable == [broken, "x"]


class TestPortions:
    def test_whole_numbers_are_taken(self):
        assert [meal_skip.portions(v) for v in (1, 2.0, "3")] == [1, 2, 3]

    def test_everything_else_feeds_nothing(self):
        assert [meal_skip.portions(v) for v in (None, 0, -1, 1.5, "x")] == [None] * 5


def test_the_shortest_lead_leaves_time_for_an_attempt():
    assert meal_skip.MIN_LEAD - meal_skip.LAST_CALL >= timedelta(seconds=30)
