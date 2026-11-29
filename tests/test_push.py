import importlib.util
from pathlib import Path
import unittest

ROOT = Path(__file__).resolve().parents[1] / "custom_components/lg_thinq_native_timer"


def load(name):
    spec = importlib.util.spec_from_file_location(name, ROOT / (name + ".py"))
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


push = load("push")
logic = load("logic")


class Coordinator:
    def __init__(self):
        self.reports = []

    def handle_update_status(self, report):
        # Model the official SDK dropping sleepTimer from normalized data.
        self.reports.append(report)
        self.data = {k: v for k, v in report.items() if k != "sleepTimer"}
        return "official result"


class PushTests(unittest.TestCase):
    def setUp(self):
        self.now = 1
        self.events = []
        self.relay = push.PushRelay(lambda *args: self.events.append(args), logic.snapshot,
                                   clock=lambda: self.now, wall_clock=lambda: 1000 + self.now)
        self.coordinator = Coordinator()
        self.relay.sync({"device": self.coordinator})

    def tearDown(self):
        self.relay.stop()

    def send(self, **timer):
        return self.coordinator.handle_update_status({"sleepTimer": timer})

    def test_raw_report_survives_official_mapping_without_changing_it(self):
        result = self.send(relativeStopTimer="SET", relativeHourToStop=0, relativeMinuteToStop=59)
        self.assertEqual(result, "official result")
        self.assertEqual(self.coordinator.data, {})
        key, report = self.events[-1]
        self.assertEqual(key, "device")
        self.assertEqual(report["observed"]["remaining_minutes"], 59)
        self.assertEqual(report["source"], "lg_push")
        self.assertEqual(report["observed_at"], 1001000)

    def test_partial_updates_merge_and_cancel_clears_old_time(self):
        self.send(relativeStopTimer="SET", relativeHourToStop=1, relativeMinuteToStop=10)
        self.send(relativeMinuteToStop=9)
        self.assertEqual(self.events[-1][1]["observed"]["remaining_minutes"], 69)
        self.send(relativeStopTimer="UNSET")
        observed = self.events[-1][1]["observed"]
        self.assertIsNone(observed["remaining_minutes"])
        self.assertEqual(observed["sleepTimer"], {"relativeStopTimer": "UNSET"})
        self.send(relativeStopTimer="SET")
        self.assertIsNone(self.events[-1][1]["observed"]["remaining_minutes"])

    def test_unrelated_reports_and_private_fields_are_not_forwarded(self):
        self.coordinator.handle_update_status({"humidity": {"currentHumidity": 60}})
        self.assertEqual(self.events, [])
        self.send(relativeStopTimer="SET", token="private", accountId="private")
        self.assertNotIn("private", str(self.events))

    def test_sync_is_idempotent_and_rebinds_after_official_reload(self):
        wrapper = self.coordinator.handle_update_status
        self.relay.sync({"device": self.coordinator})
        self.assertIs(self.coordinator.handle_update_status, wrapper)
        replacement = Coordinator()
        self.relay.sync({"device": replacement})
        self.assertNotIn("handle_update_status", vars(self.coordinator))
        self.coordinator.handle_update_status({"sleepTimer": {"relativeStopTimer": "SET"}})
        self.assertEqual(self.events, [])
        replacement.handle_update_status({"sleepTimer": {"relativeStopTimer": "UNSET"}})
        self.assertEqual(len(self.events), 1)
        self.relay.sync({})
        self.assertNotIn("handle_update_status", vars(replacement))

    def test_freshness_and_since_command_exclude_old_cached_reports(self):
        self.send(relativeStopTimer="UNSET")
        self.assertIsNone(self.relay.get("device", since=2))
        self.now = 302
        self.assertIsNone(self.relay.get("device"))

    def test_restore_respects_other_instance_adapters(self):
        other = lambda status: None
        self.coordinator.handle_update_status = other
        self.relay.stop()
        self.assertIs(self.coordinator.handle_update_status, other)

    def test_failure_in_relay_does_not_break_official_handler(self):
        self.relay.publish = lambda *_: 1 / 0
        with self.assertLogs(push.__name__, level="ERROR"):
            self.assertEqual(self.send(relativeStopTimer="UNSET"), "official result")
        self.assertEqual(len(self.coordinator.reports), 1)

    def test_returns_copies_not_mutable_cache(self):
        self.send(relativeStopTimer="UNSET")
        self.events[-1][1]["observed"]["timer_state"] = "SET"
        self.assertEqual(self.relay.get("device")["observed"]["timer_state"], "UNSET")
