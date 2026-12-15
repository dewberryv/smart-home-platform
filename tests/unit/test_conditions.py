import unittest

import tests.support.paths  # noqa: F401
from smarthome_common.conditions import Interval, condition_matches, parse_condition, time_of_day


class ConditionTests(unittest.TestCase):
    def test_parse_operators(self):
        self.assertEqual(parse_condition(">25"), Interval(low=25.0, low_closed=False))
        self.assertEqual(parse_condition(">=25"), Interval(low=25.0, low_closed=True))
        self.assertEqual(parse_condition("<-3.5"), Interval(high=-3.5, high_closed=False))
        self.assertEqual(parse_condition("=40"), Interval(40.0, True, 40.0, True))

    def test_parse_rejects_garbage(self):
        for bad in ("abc", "25", ">", ">>5", "> 2 5", ""):
            with self.assertRaises(ValueError, msg=bad):
                parse_condition(bad)

    def test_interval_intersection(self):
        self.assertTrue(parse_condition(">25").intersect(parse_condition("<20")).is_empty())
        self.assertFalse(parse_condition(">25").intersect(parse_condition("<30")).is_empty())

    def test_touching_borders(self):
        # >25 и <=25 не пересекаются, а >=25 и <=25 пересекаются в одной точке
        self.assertTrue(parse_condition(">25").intersect(parse_condition("<=25")).is_empty())
        self.assertFalse(parse_condition(">=25").intersect(parse_condition("<=25")).is_empty())

    def test_condition_matches(self):
        self.assertTrue(condition_matches(">25", 26))
        self.assertFalse(condition_matches(">25", 25))
        self.assertTrue(condition_matches(">=25", 25))

    def test_broken_condition_or_missing_value_does_not_fire(self):
        self.assertFalse(condition_matches("мусор", 30))
        self.assertFalse(condition_matches(">25", None))

    def test_time_of_day_boundaries_like_prototype(self):
        cases = {5: "night", 6: "morning", 11: "morning", 12: "day", 17: "day", 18: "evening", 22: "evening",
                 23: "night", 0: "night"}
        for hour, expected in cases.items():
            self.assertEqual(time_of_day(hour), expected, hour)


if __name__ == "__main__":
    unittest.main()
