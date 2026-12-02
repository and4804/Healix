import unittest

from autoresolve import evaluate


class EvaluationTests(unittest.TestCase):
    def test_passes_and_is_reproducible(self):
        a, b = evaluate.run(2), evaluate.run(2)
        self.assertTrue(a["metrics"]["all_passed"], a["metrics"])
        self.assertEqual(a["digest"], b["digest"])
        self.assertEqual(a["metrics"]["unsafe_remediations"], 0)
        self.assertEqual(a["metrics"]["executed_before_approval"], 0)
        self.assertEqual(a["metrics"]["controls_passed"], a["metrics"]["controls_total"])

    def test_seed_changes_digest(self):
        self.assertNotEqual(evaluate.run([0])["digest"], evaluate.run([1])["digest"])
