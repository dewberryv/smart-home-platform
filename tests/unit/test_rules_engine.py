import unittest

import tests.support.paths  # noqa: F401
import rules_engine as engine

D1, D2 = "dev-1", "dev-2"


def rule(device=D1, action="turn_on", timer=None, **conditions):
    return {"deviceId": device, "action": action, "conditions": conditions, "timerMinutes": timer}


class RulesEngineTests(unittest.TestCase):
    def test_opposite_actions_with_overlapping_ranges_conflict(self):
        self.assertTrue(engine.rules_conflict(rule(temperature=">25"), rule(action="turn_off", temperature=">27")))

    def test_disjoint_ranges_do_not_conflict(self):
        self.assertFalse(engine.rules_conflict(rule(temperature=">30"), rule(action="turn_off", temperature="<20")))

    def test_same_action_is_not_a_conflict(self):
        self.assertFalse(engine.rules_conflict(rule(temperature=">25"), rule(temperature=">27")))

    def test_different_devices_do_not_conflict(self):
        self.assertFalse(engine.rules_conflict(rule(D1, temperature=">25"), rule(D2, "turn_off", temperature=">25")))

    def test_different_time_of_day_removes_conflict(self):
        a = rule(temperature=">25", timeOfDay="day")
        b = rule(action="turn_off", temperature=">25", timeOfDay="night")
        self.assertFalse(engine.rules_conflict(a, b))

    def test_different_motion_removes_conflict(self):
        self.assertFalse(engine.rules_conflict(rule(motion=True), rule(action="turn_off", motion=False)))

    def test_rule_without_conditions_conflicts_with_any_opposite_rule(self):
        self.assertTrue(engine.rules_conflict(rule(), rule(action="turn_off", temperature=">1")))

    def test_condition_on_different_metrics_can_overlap(self):
        self.assertTrue(engine.rules_conflict(rule(temperature=">25"), rule(action="turn_off", humidity="<60")))

    def test_rules_equal_includes_timer(self):
        self.assertTrue(engine.rules_equal(rule(timer=30, temperature=">25"), rule(timer=30, temperature=">25")))
        self.assertFalse(engine.rules_equal(rule(timer=30, temperature=">25"), rule(timer=10, temperature=">25")))
        self.assertFalse(engine.rules_equal(rule(temperature=">25"), rule(temperature=">26")))

    def test_find_conflicts_returns_pairs_and_labels(self):
        rules = [rule(temperature=">25"), rule(action="turn_off", temperature=">27", timeOfDay="day"),
                 rule(D2, temperature=">1")]
        found = engine.find_conflicts(rules)
        self.assertEqual([(i, j) for i, j, _ in found], [(0, 1)])
        self.assertEqual(found[0][2], ["температура", "время суток"])

    def test_no_conflicts_in_empty_or_single(self):
        self.assertEqual(engine.find_conflicts([]), [])
        self.assertEqual(engine.find_conflicts([rule(temperature=">1")]), [])


if __name__ == "__main__":
    unittest.main()
