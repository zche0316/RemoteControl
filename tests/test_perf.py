import unittest

from agent import perf


class PerfSummaryTest(unittest.TestCase):
    def setUp(self):
        perf.flush(1.0)

    def test_summary_reports_percentiles_counters_and_resets(self):
        for ms in (1, 2, 3, 4, 100):
            perf.record("ws.handle.mouse.move", ms)
        perf.count("pump.coalesced", 3)
        perf.gauge_max("ws.control.backlog_frames", 2)
        perf.gauge_max("ws.control.backlog_frames", 7)
        lines = perf.flush(1.0)
        joined = "\n".join(lines)
        self.assertIn("ws.handle.mouse.move: n=5", joined)
        self.assertIn("p50=3.0ms", joined)
        self.assertIn("max=100.0ms", joined)
        self.assertIn("pump.coalesced: count=3", joined)
        self.assertIn("ws.control.backlog_frames: max=7", joined)
        self.assertEqual(perf.flush(1.0), [])

    def test_idle_probe_only_interval_is_not_logged(self):
        perf.record("loop.lag", 1.0)
        perf.record("main.lag", 0.5)
        self.assertEqual(perf.flush(1.0), [])
        perf.record("loop.lag", 1.0)
        perf.count("capture.sck_frames")
        self.assertTrue(any(line.startswith("loop.lag") for line in perf.flush(1.0)))

    def test_timed_records_duration(self):
        with perf.timed("input.window_control_state"):
            pass
        self.assertTrue(any(line.startswith("input.window_control_state: n=1") for line in perf.flush(1.0)))


if __name__ == "__main__":
    unittest.main()
