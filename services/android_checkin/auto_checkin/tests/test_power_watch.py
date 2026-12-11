import importlib.util
import unittest
from pathlib import Path
spec = importlib.util.spec_from_file_location("power_watch", Path(__file__).parent.parent / "monitor" / "power_watch.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


class PowerWatchTest(unittest.TestCase):
    def test_parse_power_and_level(self):
        sample = "AC powered: true\nUSB powered: false\nWireless powered: false\nDock powered: false\nlevel: 100\n"
        self.assertEqual(mod.parse_battery(sample), (True, 100))
        self.assertEqual(mod.parse_battery(sample.replace("AC powered: true", "AC powered: false")), (False, 100))

    def test_unplug_alert_is_edge_triggered(self):
        state, events = mod.transition({"powered": True, "low": False}, False, 75)
        self.assertEqual(len(events), 1)
        self.assertIn("断开", events[0][0])
        _, events = mod.transition(state, False, 70)
        self.assertEqual(events, [])
        _, events = mod.transition(state, True, 70)
        self.assertIn("恢复", events[0][0])

    def test_low_battery_hysteresis(self):
        state, events = mod.transition({"powered": False, "low": False}, False, 30)
        self.assertTrue(state["low"])
        self.assertEqual(len(events), 1)
        state, events = mod.transition(state, False, 35)
        self.assertTrue(state["low"])
        self.assertFalse(events)
        state, _ = mod.transition(state, True, 40)
        self.assertFalse(state["low"])

    def test_incomplete_sample_rejected(self):
        with self.assertRaises(ValueError):
            mod.parse_battery("level: 50\n")


if __name__ == "__main__":
    unittest.main()
