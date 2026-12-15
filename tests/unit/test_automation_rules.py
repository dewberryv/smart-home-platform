import unittest

import tests.support.paths  # noqa: F401
from automation_engine import rule_matches

SENSORS = {"temperature": 26.0, "humidity": 40.0, "light": 20, "motion": True}


def rule(**conditions):
    return {"conditions": conditions}


class RuleMatchesTests(unittest.TestCase):
    def test_all_conditions_must_hold(self):
        self.assertTrue(rule_matches(rule(temperature=">25", humidity="<50"), SENSORS, "day"))
        self.assertFalse(rule_matches(rule(temperature=">25", humidity="<30"), SENSORS, "day"))

    def test_time_of_day(self):
        self.assertTrue(rule_matches(rule(timeOfDay="day"), SENSORS, "day"))
        self.assertFalse(rule_matches(rule(timeOfDay="night"), SENSORS, "day"))

    def test_motion(self):
        self.assertTrue(rule_matches(rule(motion=True), SENSORS, "day"))
        self.assertFalse(rule_matches(rule(motion=False), SENSORS, "day"))

    def test_unknown_metric_means_rule_does_not_fire(self):
        sensors = {**SENSORS, "humidity": None, "motion": None}
        self.assertFalse(rule_matches(rule(humidity="<50"), sensors, "day"))
        self.assertFalse(rule_matches(rule(motion=True), sensors, "day"))

    def test_empty_conditions_always_match(self):
        self.assertTrue(rule_matches(rule(), SENSORS, "night"))


if __name__ == "__main__":
    unittest.main()
