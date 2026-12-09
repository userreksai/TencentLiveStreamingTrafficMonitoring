"""Automatic alignment to Tencent's daily (Beijing calendar day) settlement."""

from datetime import datetime
from decimal import Decimal
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch

from traffic_monitor import settlement
from traffic_monitor.app import Monitor
from traffic_monitor.config import validate_config
from traffic_monitor.storage import StateStore

from tests.test_app import CaptureSender, FakeClient, raw_config, today_snapshot


TB = 10**12
DIMS = [{"service": "LVB", "region": "China Mainland"}]


def bj(value):
    return int(datetime.fromisoformat(value + "+08:00").timestamp())


def known(**packages):
    """packages: id -> (left_tb, status, bought, total_tb=200)."""
    result = {}
    for identifier, spec in packages.items():
        left, status, bought = spec[:3]
        total = spec[3] if len(spec) > 3 else 200
        result[identifier] = {"total": str(int(Decimal(str(total)) * TB)),
                              "left": str(int(Decimal(str(left)) * TB)),
                              "status": status, "bought": bought, "expires": bj("2027-11-10T16:43:26")}
    return result


def uniform(state, start, end, tb_per_day):
    per_bucket = int(Decimal(str(tb_per_day)) * TB / 288)
    settlement.upsert(state, [{"time": t, "service": "LVB", "region": "China Mainland", "bytes": per_bucket}
                              for t in range(start, end, 300)], end)
    return per_bucket


class ObserveTests(unittest.TestCase):
    def test_previous_beijing_day_settlement_moves_watermark(self):
        state = settlement.new_state()
        uniform(state, bj("2026-11-09T00:00:00"), bj("2026-11-10T10:00:00"), 10)
        self.assertEqual("bootstrap", settlement.observe(
            state, known(a=(23.6, 1, None)), bj("2026-11-10T03:00:00"), DIMS, "3")["status"])
        self.assertEqual("unchanged", settlement.observe(
            state, known(a=(23.6, 1, None)), bj("2026-11-10T04:00:00"), DIMS, "3")["status"])
        # 05:31 settlement deducts all of 11/09 (10 TB) and nothing of 11/10.
        event = settlement.observe(state, known(a=(13.6, 1, None)), bj("2026-11-10T05:35:00"), DIMS, "3")
        self.assertEqual("aligned", event["status"])
        self.assertEqual(bj("2026-11-10T00:00:00"), state["watermark"])

    def test_mismatch_after_first_alignment_is_accepted_as_official(self):
        state = settlement.new_state()
        uniform(state, bj("2026-11-09T00:00:00"), bj("2026-11-10T10:00:00"), 10)
        settlement.observe(state, known(a=(23.6, 1, None)), bj("2026-11-10T03:00:00"), DIMS)
        state["watermark"] = bj("2026-11-09T00:00:00")
        # Official 4 TB vs local 10 TB: no tolerance, Tencent wins.
        event = settlement.observe(state, known(a=(19.6, 1, None)), bj("2026-11-10T05:35:00"), DIMS)
        self.assertEqual("aligned", event["status"])
        self.assertEqual(bj("2026-11-10T00:00:00"), state["watermark"])
        self.assertEqual(str(int(Decimal("19.6") * TB)), state["base"]["a"]["left"])
        # A late update of the same settled day is applied as a revision.
        self.assertEqual("revised", settlement.observe(
            state, known(a=(13.6, 1, None)), bj("2026-11-10T05:40:00"), DIMS)["status"])
        self.assertEqual(str(int(Decimal("13.6") * TB)), state["base"]["a"]["left"])
        self.assertEqual(bj("2026-11-10T00:00:00"), state["watermark"])

    def test_exhausted_packages_accept_a_short_settlement_as_overflow(self):
        state = settlement.new_state()
        uniform(state, bj("2026-12-03T00:00:00"), bj("2026-12-04T10:00:00"), 9)
        settlement.observe(state, known(a=(1.897, 1, None)), bj("2026-12-04T03:00:00"), DIMS, "3")
        event = settlement.observe(state, known(a=(0, 4, None)), bj("2026-12-04T05:35:00"), DIMS, "3")
        self.assertEqual("aligned", event["status"])
        self.assertTrue(event["overflow"])

    def test_first_alignment_still_needs_a_complete_local_day(self):
        state = settlement.new_state()
        uniform(state, bj("2026-11-09T06:00:00"), bj("2026-11-10T10:00:00"), 10)
        settlement.observe(state, known(a=(23.6, 1, None)), bj("2026-11-10T03:00:00"), DIMS, "3")
        event = settlement.observe(state, known(a=(13.6, 1, None)), bj("2026-11-10T05:35:00"), DIMS, "3")
        self.assertEqual("pending", event["status"])
        self.assertIsNone(event["checked"][0]["local"])

    def test_aligned_state_accepts_settlement_even_without_local_data(self):
        state = settlement.new_state()
        settlement.observe(state, known(a=(23.6, 1, None)), bj("2026-12-08T03:00:00"), DIMS)
        state["watermark"] = bj("2026-12-08T00:00:00")
        event = settlement.observe(state, known(a=(16.2, 1, None)), bj("2026-12-09T12:00:00"), DIMS)
        self.assertEqual("aligned", event["status"])
        self.assertIsNone(event["local"])
        self.assertEqual(bj("2026-12-09T00:00:00"), state["watermark"])


class EstimateTests(unittest.TestCase):
    def aligned_state(self, watermark, packages):
        state = settlement.new_state()
        state.update(watermark=watermark, base=packages)
        return state

    def lots(self, result):
        return {lot["id"]: Decimal(lot["remaining_bytes"]) / TB for lot in result["funding_lots"]}

    def test_november_tenth_package_change_only_corrects_the_package_in_use(self):
        # 321018 had 12.747 TB after the 11/10 settlement; 321729 bought 16:43.
        midnight = bj("2026-11-10T00:00:00")
        packages = known(**{"321018": ("12.746671380942", 1, bj("2026-10-27T11:59:49")),
                            "321729": (200, 0, bj("2026-11-10T16:43:26"))})
        state = self.aligned_state(midnight, packages)
        uniform(state, midnight, bj("2026-11-10T17:00:00"), "6.24")
        result = settlement.estimate(state, packages, bj("2026-11-10T17:00:00"), DIMS, 0, "1")
        lots = self.lots(result)
        self.assertAlmostEqual(12.7467 - 6.24 * 17 / 24, float(lots["321018"]), places=2)
        self.assertEqual(Decimal(200), lots["321729"])
        self.assertTrue(all(value <= 200 for value in lots.values()))
        self.assertEqual("0", result["overrun_bytes"])

    def test_december_fourth_same_day_purchase_covers_morning_overflow(self):
        midnight = bj("2026-12-04T00:00:00")
        old = known(**{"321729": ("1.897", 1, bj("2026-11-10T16:43:26"))})
        state = self.aligned_state(midnight, old)
        uniform(state, midnight, bj("2026-12-04T12:00:00"), 9)
        before = settlement.estimate(state, old, bj("2026-12-04T12:00:00"), DIMS, 0, "1")
        self.assertEqual("0", before["estimated_remaining_bytes"])
        self.assertAlmostEqual(4.5 - 1.897, int(before["overrun_bytes"]) / TB, places=2)
        # A package bought at 15:00 the same Beijing day takes part in the
        # next settlement of that day, so it covers the morning overflow.
        now_known = dict(old, **known(new=(200, 0, bj("2026-12-04T15:00:00"))))
        uniform(state, midnight, bj("2026-12-04T16:00:00"), 9)
        after = settlement.estimate(state, now_known, bj("2026-12-04T16:00:00"), DIMS, 0, "1")
        self.assertEqual("0", after["overrun_bytes"])
        lots = self.lots(after)
        self.assertEqual(0, lots["321729"])
        self.assertAlmostEqual(200 - (6 - 1.897), float(lots["new"]), places=2)

    def test_package_bought_after_midnight_cannot_cover_previous_day(self):
        watermark = bj("2026-12-04T00:00:00")
        packages = known(old=(1, 1, None), new=(200, 0, bj("2026-12-05T03:00:00")))
        state = self.aligned_state(watermark, packages)
        uniform(state, watermark, bj("2026-12-05T04:00:00"), 9)
        result = settlement.estimate(state, packages, bj("2026-12-05T04:00:00"), DIMS, 0, "1")
        # All of 12/04 beyond 1 TB is overflow; only 12/05 usage hits the new package.
        self.assertAlmostEqual(8, int(result["overrun_bytes"]) / TB, places=2)
        self.assertAlmostEqual(200 - 1.5, float(self.lots(result)["new"]), places=2)


class MonitorSettlementTests(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        path = Path(temp.name) / "state.json"
        raw = raw_config(path, calibrated=False)
        raw["accounts"][0]["package_names"] = {}
        self.config = validate_config(raw)
        self.store = StateStore(path)
        self.sender = CaptureSender()
        self.monitor = Monitor(self.config, self.store, sender=self.sender, client_factory=FakeClient)
        self.packages = [self.package("321018", "23.6", 1)]
        patch("traffic_monitor.app.fetch_packages", side_effect=lambda client: self.packages).start()
        per_bucket = 10 * TB // 288

        def usage(client, start, end, services, regions):
            return [{"time": t, "service": s, "region": r, "bytes": per_bucket if s == "LVB" else 0}
                    for s in services for r in regions for t in range(start, end, 300)]
        patch("traffic_monitor.app.fetch_billable_buckets", side_effect=usage).start()
        patch("traffic_monitor.app.fetch_today_downstream", side_effect=today_snapshot).start()
        self.addCleanup(patch.stopall)

    @staticmethod
    def package(identifier, left_tb, status, bought="2026-10-27 11:59:49"):
        return {"Id": identifier, "Type": 0, "Status": status, "Total": 200 * TB,
                "Left": int(Decimal(left_tb) * TB), "BuyTime": bought, "ExpireTime": "2027-11-10 16:43:26"}

    def record(self):
        return self.store.state["accounts"][self.config["accounts"][0]["_id"]]

    def test_aligns_without_anchor_and_reports_each_package(self):
        self.monitor.sample(bj("2026-11-10T03:00:00"))
        self.assertIsNone(self.record()["settlement"]["watermark"])
        self.packages = [self.package("321018", "13.6", 1)]
        self.assertTrue(self.monitor.sample(bj("2026-11-10T05:35:00")))
        self.assertEqual(bj("2026-11-10T00:00:00"), self.record()["settlement"]["watermark"])
        self.packages = [self.package("321018", "13.6", 1),
                         self.package("321729", "200", 0, "2026-11-10 16:43:26")]
        self.assertTrue(self.monitor.sample(bj("2026-11-10T17:05:00")))
        text = self.monitor.report_text(bj("2026-11-10T17:00:00"), bj("2026-11-10T17:05:00"))
        lines = text.splitlines()
        self.assertIn("云直播流量包 200.000 TB（ID 321729）备用未使用", lines)
        self.assertIn("流量包估算剩余：200.000 TB（100.00%）", lines)
        expected_old = Decimal("13.6") - Decimal(10 * TB // 288) * 205 / TB
        self.assertIn("流量包估算剩余：%.3f TB（%.2f%%）" % (expected_old, expected_old / 2), lines)
        self.assertEqual("一小时内流量包用量：0.416667 TB", lines[-1])

    def test_pending_mismatch_is_reported_after_three_hours(self):
        self.monitor.sample(bj("2026-11-10T03:00:00"))
        self.packages = [self.package("321018", "20", 1)]
        self.monitor.sample(bj("2026-11-10T05:35:00"))
        self.monitor.sample(bj("2026-11-10T08:40:00"))
        self.monitor.queue.drain(bj("2026-11-10T08:40:00"))
        self.assertTrue(any("与本地折算不一致" in text for text in self.sender.route("error")))
        self.assertIsNone(self.record()["settlement"]["watermark"])

    def test_aligned_account_takes_mismatched_settlement_and_clears_old_incident(self):
        self.monitor.sample(bj("2026-11-10T03:00:00"))
        self.packages = [self.package("321018", "13.6", 1)]
        self.monitor.sample(bj("2026-11-10T05:35:00"))
        self.assertEqual(bj("2026-11-10T00:00:00"), self.record()["settlement"]["watermark"])
        # Same situation as the production alert: an old pending mismatch is open.
        name = self.config["accounts"][0]["name"]
        self.record()["settlement"]["pending"] = {"since": bj("2026-11-11T08:00:00"), "delta": "1"}
        self.monitor.queue.incident(name + "/settlement", "旧异常", bj("2026-11-11T08:00:00"), fingerprint="pending/1")
        # Next settlement differs a lot from local usage (10 TB local vs 1 TB official).
        self.packages = [self.package("321018", "12.6", 1)]
        self.monitor.sample(bj("2026-11-11T09:00:00"))
        self.monitor.sample(bj("2026-11-11T13:00:00"))
        self.monitor.queue.drain(bj("2026-11-11T13:00:00"))
        self.assertEqual(bj("2026-11-11T00:00:00"), self.record()["settlement"]["watermark"])
        self.assertIsNone(self.record()["settlement"]["pending"])
        self.assertFalse(any("与本地折算不一致" in text for text in self.sender.route("error")))
        self.assertEqual(str(int(Decimal("12.6") * TB)), self.record()["settlement"]["base"]["321018"]["left"])

if __name__ == "__main__":
    unittest.main()
