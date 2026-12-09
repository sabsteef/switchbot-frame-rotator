from datetime import time

import pytest

import rules


@pytest.mark.parametrize(
    "now, quiet",
    [(time(22, 59), False), (time(23, 0), True), (time(3, 0), True), (time(7, 59), True), (time(8, 0), False), (time(12, 0), False)],
)
def test_quiet_hours_past_midnight(now, quiet):
    assert rules.in_quiet_hours(now, "23:00", "08:00") is quiet


@pytest.mark.parametrize("now, quiet", [(time(12, 59), False), (time(13, 0), True), (time(14, 59), True), (time(15, 0), False)])
def test_quiet_hours_same_day(now, quiet):
    assert rules.in_quiet_hours(now, "13:00", "15:00") is quiet


def test_equal_start_and_end_means_never_quiet():
    assert rules.in_quiet_hours(time(3, 0), "08:00", "08:00") is False


@pytest.mark.parametrize("bad", ["24:00", "8:00", "08:60", "ab:cd", ""])
def test_parse_rejects_bad_times(bad):
    with pytest.raises(ValueError):
        rules.parse_hhmm(bad)


PEOPLE = [
    {"entity_id": "person.alice", "state": "not_home"},
    {"entity_id": "person.bob", "state": "work"},
    {"entity_id": "person.car", "state": "home"},
]


def test_anyone_home_counts_everyone_by_default():
    assert rules.anyone_home(PEOPLE, None) is True


def test_anyone_home_ignores_people_not_counted():
    assert rules.anyone_home(PEOPLE, ["person.alice", "person.bob"]) is False


def test_other_zones_are_not_home():
    assert rules.anyone_home([{"entity_id": "person.x", "state": "work"}], None) is False
