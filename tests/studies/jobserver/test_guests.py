"""Remote study accounting and ownership, without Tart."""
from contextlib import ExitStack, redirect_stdout
import io
import json
from pathlib import Path
import tempfile
import unittest
from unittest.mock import Mock, patch

import analysis
import guests
from test_analysis import build


class GuestTests(unittest.TestCase):
    def setUp(self):
        root = guests.REPO / "build"
        root.mkdir(exist_ok=True)
        self.work = Path(self.enterContext(tempfile.TemporaryDirectory(dir=root)))

    def test_dependent_counts_and_only_active_builds_supply_implicit_slots(self):
        builds = {"native": build([(0, 4), (0, 4)]), "short": build([(1, 2)], submitted=1, admitted=1),
                  "g1": build([(0, 1)]), "g2": build([(0, 1), (0, 1)]),
                  "check": build([(2, 6), (2, 4), (2, 4)], submitted=2, admitted=2)}
        result = analysis.guest_trial(builds, 2, 3)
        self.assertEqual(result["batch_s"], 6)
        self.assertEqual(result["check_s"], 5)
        self.assertEqual(result["jobs_per_s"], 9 / 6)
        self.assertEqual(result["mean_running"], 20 / 6)
        self.assertEqual(result["peak_running"], 5)
        self.assertEqual(result["over_pool_s"], 4)
        self.assertEqual(result["peak_beyond_implicit"], 3)
        self.assertEqual(result["over_budget_s"], 2)
        self.assertEqual(result["guest_peaks"], {"g1": 1, "g2": 2})
        static = analysis.guest_trial(builds, 2, 3, static=True)
        self.assertEqual(static["peak_beyond_implicit"], 4)
        self.assertEqual(static["builds"]["g2"]["implicit_seconds"], 0)
        self.assertEqual(static["builds"]["g2"]["token_seconds"], 2)

    def test_compare_each_median_to_its_own_best_static(self):
        trials = [{"policy": policy, "batch_s": batch, "check_s": check}
                  for policy, batch, check in [("third", 20, 10), ("vcpus", 10, 12),
                                               ("pool", 8, 11), ("pool", 9, 8), ("pool", 90, 7)]]
        self.assertEqual(guests.change(trials, "batch_s"), ("vcpus", -1, -10))
        self.assertEqual(guests.change(trials, "check_s"), ("third", -2, -20))

    def test_report_keeps_runs_and_individual_builds_separate(self):
        setup = dict(record="setup", pool=3, vcpus=2, repeat=1)
        times = {n: dict(elapsed_s=i, queue_s=0) for i, n in enumerate((*guests.NAMES, "short", "check"), 1)}
        stats = {g: dict(moved=3, most_held=1, wait_ns=[9000000, 1000000, 2000000], cpu_s=1, returned_at_end=1)
                 for g in ("g1", "g2")}
        trials = [dict(record="trial", policy=p, builds=times, batch_s=10, check_s=10, jobs_per_s=1, mean_running=1,
                       peak_running=4, guest_peaks={"g1": 2, "g2": 2}, over_pool_s=1, peak_beyond_implicit=3,
                       over_budget_s=0, stats={g: dict(s, limit=n) for (g, s), n in zip(stats.items(), grants)},
                       offsets={g: dict(offset_ns=100, round_trip_ns=100) for g in stats},
                       offsets_after={"g1": dict(offset_ns=200), "g2": dict(offset_ns=-900)})
                  for p, grants in zip(guests.POLICIES, [(1, 1), (2, 1), (2, 2)])]
        cut = dict(record="interrupt", stats=stats, status_after=dict(free=3), recovery_s=0.25, from_cut_s=0.5,
                   exclusive_after_last_s=1, exclusive_after_clients_s=0.5, peak_beyond_implicit=2, exits={"g2": 1})
        path = self.work / "results"
        path.write_text("\n".join(map(json.dumps, [setup, *trials, cut])))
        with redirect_stdout(io.StringIO()) as output:
            guests.report(Mock(results=[path, path]))
        self.assertEqual(output.getvalue().count("| pool | 1 |"), 2)
        self.assertIn("1.0000 | 2.0000 | 3.0000 | 4.0000 | 5.0000", output.getvalue())
        self.assertIn("0.250000", output.getvalue())
        self.assertIn("| third | 1 | 1 |", output.getvalue())
        self.assertIn("| vcpus | 2 | 1 |", output.getvalue())
        self.assertIn("largest absolute offset change: 1000 ns", output.getvalue())
        self.assertIn("relay wait_ms_median: 2.00", output.getvalue())
        self.assertIn("relay wait_ms_p95: 9.00", output.getvalue())

    def test_cut_waits_for_exclusive_queue_and_observes_full_pool_before_resuming(self):
        leases = [dict(label=name, state="running") for name in guests.NAMES]
        running = dict(leases=leases, pool_size=4, free=2, held=0)
        queued = dict(running, leases=leases + [dict(label="exclusive", state="queued")])
        gate = self.work / "gate"
        victim = Mock()
        victim.run.return_value = "1000000001\n2000000001"
        snapshots = [running, running, queued, queued, dict(queued, free=4)]
        with patch.object(guests, "pool_status", side_effect=snapshots) as observe:
            result = guests.interrupt(Mock(), victim, Mock(return_value=Mock(submitted=1)), gate, 4, 1)
        victim.lab.tart.stop.assert_called_once_with(victim.vm)
        self.assertEqual(observe.call_count, len(snapshots))
        self.assertEqual(result["starts"], [1, 2])
        self.assertEqual(result["status_before"], queued)
        self.assertEqual(result["status_restored"]["free"], 4)
        self.assertTrue(gate.exists())

    def test_partial_clone_disposed_under_claim_only(self):
        lab = Mock(state=self.work)
        lab.reg = guests.registry.Registry(self.work)
        lab.tart.clone.side_effect = RuntimeError("clone failed")
        disposed = []

        def dispose(name, evidence):
            self.assertIn(name, lab.reg.live)
            disposed.append(name)
            lab.reg.release(name)
            return []

        lab._dispose.side_effect = dispose
        lab.reg.claim("busybee-lab-other", "worker", "linux", "other", "")
        with self.assertRaisesRegex(RuntimeError, "clone failed"), ExitStack() as stack:
            guests.clone(stack, lab, {"candidate": "baseline", "image": "source"}, "deadline")
        self.assertEqual(disposed, [lab.tart.clone.call_args.args[1]])
        self.assertEqual(list(lab.reg.entries()), ["busybee-lab-other"])
