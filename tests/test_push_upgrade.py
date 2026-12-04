"""Offline regressions for adding upstream accounting to existing ledgers."""

from copy import deepcopy
from datetime import datetime, timezone
import hashlib
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

from test_app import ANCHOR, CaptureSender, FakeClient, raw_config, today_snapshot
from test_auto_packages import MB, plan
from traffic_monitor.app import Monitor
from traffic_monitor.config import validate_config
from traffic_monitor.storage import StateStore
from traffic_monitor.tencent import TencentError, fetch_billable_buckets


class PushUpgradeTests(unittest.TestCase):
    def setUp(self):
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.path = Path(temporary.name) / "state.json"
        self.raw = raw_config(self.path)
        self.raw["accounts"][0]["anchor"].update(
            remaining_tb="0.00004", total_tb="0.0001")
        self.config = validate_config(self.raw)
        self.account = self.config["accounts"][0]
        self.legacy_config = deepcopy(self.config)
        legacy = self.legacy_config["accounts"][0]
        legacy["services"] = ["LVB"]
        old_scope = {"anchor": self.raw["accounts"][0]["anchor"],
                     "regions": ["China Mainland"], "services": ["LVB"]}
        legacy["_anchor_id"] = hashlib.sha256(
            json.dumps(old_scope, sort_keys=True).encode()).hexdigest()
        legacy.pop("_pre_push_anchor_id", None)
        self.store = StateStore(self.path)
        self.sender = CaptureSender()
        self.plans = [plan()]
        self.amounts = {}
        self.omitted = set()
        self.through = None
        self.packages = patch("traffic_monitor.app.fetch_packages",
                              side_effect=lambda _client: self.plans).start()
        self.usage = patch("traffic_monitor.app.fetch_billable_buckets",
                           side_effect=self.fetch).start()
        patch("traffic_monitor.app.fetch_today_downstream", side_effect=today_snapshot).start()
        patch("traffic_monitor.tencent._open_request",
              side_effect=AssertionError("Real cloud requests are forbidden")).start()
        self.addCleanup(patch.stopall)
        self.monitor = self.make_monitor(self.legacy_config)

    def make_monitor(self, config=None):
        return Monitor(config or self.config, self.store, sender=self.sender,
                       client_factory=FakeClient)

    def fetch(self, _client, start, end, services, regions):
        rows = []
        for timestamp in range(start, end, 300):
            if self.through is not None and timestamp >= self.through:
                continue
            for service in services:
                for region in regions:
                    if (timestamp, service, region) in self.omitted:
                        continue
                    rows.append({"time": timestamp, "service": service, "region": region,
                                 "bytes": self.amounts.get((timestamp, service, region), 0)})
        return rows

    def record(self):
        return self.store.state["accounts"][self.account["_id"]]

    def legacy_sample(self, offset=10800):
        self.assertTrue(self.monitor.sample(ANCHOR + offset))
        self.store.save()

    def upgrade(self):
        self.monitor = self.make_monitor()

    def restart(self):
        self.store = StateStore(self.path)
        self.store.load()
        self.upgrade()

    def test_upgrade_backfills_push_older_than_the_regular_lookback(self):
        self.amounts[(ANCHOR, "LVB", "China Mainland")] = 5 * MB
        self.legacy_sample()
        self.assertEqual(str(35 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.amounts[(ANCHOR, "PUSH", "China Mainland")] = 10 * MB
        self.amounts[(ANCHOR + 300, "PUSH", "China Mainland")] = 3 * MB
        self.upgrade()
        self.assertTrue(self.monitor.sample(ANCHOR + 11100))
        self.assertLessEqual(self.usage.call_args.args[1], ANCHOR)
        self.assertIn("PUSH", self.usage.call_args.args[3])
        self.assertEqual(str(22 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertEqual(self.account["_anchor_id"], self.record()["anchor_id"])
        self.assertNotIn("push_backfill_pending", self.record())

    def test_migration_preserves_purchases_refunds_and_sent_alert_latches(self):
        self.legacy_sample(300)
        self.plans.extend([
            plan(identifier="active-new", bought=ANCHOR + 600, left=100 * MB),
            plan(identifier="refunded-new", bought=ANCHOR + 600, left=100 * MB),
        ])
        self.legacy_sample(900)
        self.plans[-1]["Status"] = 5
        self.legacy_sample(1200)
        self.plans.pop()
        original = self.record()
        funding = deepcopy(original["funding"])
        original["last_threshold"] = "50"
        original["last_threshold_at"] = ANCHOR + 300
        original["last_runway_at"] = ANCHOR + 300
        self.monitor.queue.enqueue("balance", "threshold/%s/50/old" % self.account["_id"],
                                   "old balance", ANCHOR + 1200)
        self.monitor.queue.enqueue("normal", "report/old", "old report", ANCHOR + 1200)
        self.monitor.queue.enqueue("error", "unrelated", "keep this", ANCHOR + 1200)
        self.upgrade()
        migrated = self.monitor.record_for(self.account, ANCHOR + 10800)
        self.assertIs(original, migrated)
        self.assertEqual(funding, migrated["funding"])
        self.assertEqual("50", migrated["last_threshold"])
        self.assertEqual(ANCHOR + 300, migrated["last_runway_at"])
        self.assertFalse(any(item["text"] in ("old balance", "old report")
                             for item in self.store.state["outbox"]))
        self.assertTrue(any(item["text"] == "keep this" for item in self.store.state["outbox"]))
        self.amounts[(ANCHOR, "PUSH", "China Mainland")] = 10 * MB
        self.assertTrue(self.monitor.sample(ANCHOR + 11100))
        self.assertEqual(str(130 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertEqual(funding["credits"], self.record()["funding"]["credits"])
        self.assertEqual(str(40 * MB), self.record()["ledger"]["balance_bytes"])

    def test_completed_backfill_survives_restart_without_double_deduction(self):
        self.legacy_sample()
        self.amounts[(ANCHOR, "PUSH", "China Mainland")] = 10 * MB
        self.upgrade()
        self.assertTrue(self.monitor.sample(ANCHOR + 11100))
        self.restart()
        self.assertTrue(self.monitor.sample(ANCHOR + 11400))
        self.assertGreater(self.usage.call_args.args[1], ANCHOR)
        self.assertEqual(str(30 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertNotIn("push_backfill_pending", self.record())

    def test_failed_backfill_remains_pending_across_restart_and_retries_history(self):
        self.legacy_sample()
        self.upgrade()
        self.usage.side_effect = TencentError("InternalError", "offline push query failed")
        self.assertFalse(self.monitor.sample(ANCHOR + 11100))
        self.assertTrue(self.record()["push_backfill_pending"])
        self.assertFalse(self.record()["quality"])
        target = self.record()["push_backfill_until"]
        self.restart()
        self.usage.side_effect = self.fetch
        self.amounts[(ANCHOR, "PUSH", "China Mainland")] = 10 * MB
        self.assertTrue(self.monitor.sample(ANCHOR + 11400))
        self.assertLessEqual(self.usage.call_args.args[1], ANCHOR)
        self.assertEqual(ANCHOR + 11100, target)
        self.assertEqual(str(30 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertNotIn("push_backfill_pending", self.record())

    def test_missing_historical_push_record_cannot_complete_backfill(self):
        self.legacy_sample()
        self.upgrade()
        self.omitted.add((ANCHOR + 300, "PUSH", "China Mainland"))
        self.assertFalse(self.monitor.sample(ANCHOR + 11100))
        self.assertTrue(self.record()["push_backfill_pending"])
        self.assertFalse(self.record()["quality"])
        self.assertGreater(self.record()["result"]["internal_missing_intervals"], 0)
        self.omitted.clear()
        self.assertTrue(self.monitor.sample(ANCHOR + 11400))
        self.assertNotIn("push_backfill_pending", self.record())

    def test_backfill_beyond_history_limit_keeps_existing_ledger_and_pending_state(self):
        self.legacy_sample()
        original = self.record()["ledger"]
        self.config["sampling"]["max_backfill_days"] = 1
        self.upgrade()
        self.usage.reset_mock()
        self.assertFalse(self.monitor.sample(ANCHOR + 2 * 86400))
        self.usage.assert_not_called()
        self.assertIs(original, self.record()["ledger"])
        self.assertTrue(self.record()["push_backfill_pending"])
        self.assertFalse(self.record()["quality"])

    def test_fixed_backfill_target_completes_despite_a_new_delayed_tail(self):
        self.legacy_sample()
        self.upgrade()
        self.monitor.record_for(self.account, ANCHOR + 10800)
        self.through = ANCHOR + 10800
        self.assertTrue(self.monitor.sample(ANCHOR + 11100))
        self.assertNotIn("push_backfill_pending", self.record())
        self.assertEqual(300, self.record()["result"]["data_lag_seconds"])

    def test_existing_push_ledger_refreshes_history_once_without_rebuilding(self):
        self.monitor = self.make_monitor()
        self.assertTrue(self.monitor.sample(ANCHOR + 10800))
        initialized = self.record()["funding"]["initialized_at"]
        # A 1.4.0 ledger may already contain PUSH but has never had a full
        # history refresh; a completed scope alone is not an upgrade marker.
        self.record().pop("push_history_version", None)
        self.store.save()
        self.amounts[(ANCHOR, "PUSH", "China Mainland")] = 10 * MB
        self.restart()
        ledger = self.record()["ledger"]
        self.assertTrue(self.monitor.sample(ANCHOR + 11100))
        self.assertLessEqual(self.usage.call_args.args[1], ANCHOR)
        self.assertIs(ledger, self.record()["ledger"])
        self.assertEqual(initialized, self.record()["funding"]["initialized_at"])
        self.assertEqual(str(30 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertEqual(1, self.record()["push_history_version"])
        self.restart()
        self.assertTrue(self.monitor.sample(ANCHOR + 11400))
        self.assertGreater(self.usage.call_args.args[1], ANCHOR)
        self.assertEqual(str(30 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertNotIn("push_backfill_pending", self.record())

    def test_upgrade_recovers_fourteen_days_of_push_and_does_not_double_deduct(self):
        day_fourteen = 14 * 86400
        self.legacy_sample(day_fourteen)
        self.amounts[(ANCHOR, "PUSH", "China Mainland")] = 20 * MB
        self.amounts[(ANCHOR + 86400, "PUSH", "China Mainland")] = 5 * MB
        self.upgrade()
        self.assertTrue(self.monitor.sample(ANCHOR + day_fourteen + 300))
        self.assertLessEqual(self.usage.call_args.args[1], ANCHOR)
        self.assertEqual(str(15 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertEqual(1, self.record()["push_history_version"])
        self.assertNotIn("push_backfill_pending", self.record())
        self.restart()
        self.assertTrue(self.monitor.sample(ANCHOR + day_fourteen + 600))
        self.assertGreater(self.usage.call_args.args[1], ANCHOR)
        self.assertEqual(str(15 * MB), self.record()["result"]["estimated_remaining_bytes"])

    def test_real_collector_empty_push_is_healthy_then_late_usage_replaces_zero_once(self):
        self.raw["accounts"][0]["anchor"]["remaining_tb"] = "0.0001"
        self.config = validate_config(self.raw)
        self.account = self.config["accounts"][0]
        self.plans = [plan(left=100 * MB)]
        client = Mock()
        reported_push = {}

        def response(action, params):
            start = int(datetime.fromisoformat(params["StartTime"].replace("Z", "+00:00")).timestamp())
            end = int(datetime.fromisoformat(params["EndTime"].replace("Z", "+00:00")).timestamp())
            points = range(start, end, 300)
            if action == "DescribePushBandwidthAndFluxList":
                points = [timestamp for timestamp in points if timestamp in reported_push]
            rows = [{"Time": datetime.fromtimestamp(timestamp, timezone.utc).isoformat(),
                     "Flux": reported_push.get(timestamp, 0)
                     if action == "DescribePushBandwidthAndFluxList" else 0}
                    for timestamp in points]
            return {"DataInfoList": rows}

        client.call.side_effect = response
        self.usage.side_effect = fetch_billable_buckets
        self.monitor = Monitor(self.config, self.store, sender=self.sender,
                               client_factory=lambda *_args, **_kwargs: client)
        self.assertTrue(self.monitor.sample(ANCHOR + 300))
        self.monitor.queue.drain(ANCHOR + 300)
        self.assertTrue(self.record()["quality"])
        self.assertEqual([], self.sender.route("error"))
        self.assertEqual([], self.sender.route("balance"))
        self.assertEqual("0", self.record()["result"]["consumed_bytes"])
        reported_push[ANCHOR] = 10  # MB, returned after the first empty response.
        self.assertTrue(self.monitor.sample(ANCHOR + 600))
        self.assertEqual(str(90 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertEqual(str(10 * MB), self.record()["result"]["consumed_bytes"])
        self.assertTrue(self.monitor.sample(ANCHOR + 900))
        self.assertEqual(str(90 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertEqual(str(10 * MB), self.record()["result"]["consumed_bytes"])

    def test_actual_anchor_revision_still_rebuilds_instead_of_migrating(self):
        self.legacy_sample()
        old_ledger = self.record()["ledger"]
        changed = deepcopy(self.raw)
        changed["accounts"][0]["anchor"]["revision"] = "corrected-balance"
        changed["accounts"][0]["anchor"]["remaining_tb"] = "0.00003"
        self.config = validate_config(changed)
        self.account = self.config["accounts"][0]
        self.upgrade()
        migrated = self.monitor.record_for(self.account, ANCHOR + 11100)
        self.assertIsNot(old_ledger, migrated["ledger"])
        self.assertEqual(str(30 * MB), migrated["ledger"]["balance_bytes"])
        self.assertEqual({}, migrated["ledger"]["buckets"])
        self.assertNotIn("funding", migrated)
        self.assertTrue(self.monitor.sample(ANCHOR + 11100))
        self.assertEqual(str(30 * MB), self.record()["result"]["estimated_remaining_bytes"])
        self.assertNotIn("push_backfill_pending", self.record())


if __name__ == "__main__":
    unittest.main()
