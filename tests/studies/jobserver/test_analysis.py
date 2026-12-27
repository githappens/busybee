import unittest

import analysis


def build(jobs, submitted=0.0, admitted=0.0, exited=None):
    return {"submitted": submitted, "admitted": admitted, "exited": exited or max(e for _, e in jobs), "jobs": jobs}


class AnalysisTests(unittest.TestCase):
    def test_in_flight_merges_a_handoff(self):
        self.assertEqual(analysis.in_flight([(0, 1), (1, 2), (0, 2)]), [(0, 2), (1, 2), (2, 0)])

    def test_zero_progress_counts_the_wait_for_the_first_job_and_later_gaps(self):
        self.assertEqual(analysis.zero_progress(build([(1, 2), (5, 6)])), [3, 1])

    def test_a_stall_excludes_the_wait_for_the_first_job(self):
        found = analysis.trial({"a": build([(3, 4), (5, 6)])}, pool=2)["builds"]["a"]
        self.assertEqual((found["longest_zero_progress_s"], found["longest_stall_s"]), (3, 1))

    def test_time_after_the_last_start_is_not_a_stall(self):
        self.assertEqual(analysis.zero_progress(build([(0, 4), (1, 2)])), [])

    def test_a_starved_build_stays_in_the_overlap(self):
        a, b = build([(0, 10), (10, 11)]), build([(9, 10), (10, 11)])
        self.assertEqual(analysis.overlap([a, b]), (0.0, 10))
        self.assertAlmostEqual(analysis.shares([a, b], 0, 10)[1], 1 / 11)

    def test_implicit_and_token_time_are_apart(self):
        found = analysis.trial({"a": build([(0, 2), (0, 2), (0, 2)])}, pool=2)
        self.assertEqual((found["builds"]["a"]["implicit_seconds"], found["builds"]["a"]["token_seconds"]), (2, 4))
        self.assertEqual((found["peak_running"], found["over_pool_s"]), (3, 2))

    def test_queue_time_is_apart_from_progress(self):
        found = analysis.trial({"a": build([(4, 5)], submitted=1.0, admitted=3.0)}, pool=2)["builds"]["a"]
        self.assertEqual((found["queue_s"], found["first_job_s"], found["elapsed_s"], found["after_admission_s"]),
                         (2, 1, 4, 2))


if __name__ == "__main__":
    unittest.main()
