import unittest

from archaeology.holdout import blind_outputs, score_grades, wilson


def answer(text, sha="a" * 40, quote="because"):
    return {"kind": "answer", "text": text, "citations": [{"sha": sha, "quote": quote}]}


ABSTAIN = {"kind": "abstain", "text": "", "citations": []}


class BlindTest(unittest.TestCase):
    def test_abstentions_hidden_and_identical_answers_merged(self):
        page, key = blind_outputs("q1", {"agent": answer("x"), "baseline": answer("x"),
                                         "always_abstain": ABSTAIN})
        self.assertEqual(len(page), 1)
        self.assertEqual(sorted(key["A"]), ["agent", "baseline"])
        self.assertNotIn("systems", page[0])

    def test_shuffle_is_stable_per_question(self):
        results = {"agent": answer("x"), "baseline": answer("y"), "always_abstain": ABSTAIN}
        self.assertEqual(blind_outputs("q1", results), blind_outputs("q1", results))


class ScoreTest(unittest.TestCase):
    def test_rates_follow_the_graders_call(self):
        key = {
            # a reason exists; the agent found it, the baseline gave a "what"
            "q1": {"letters": {"A": ["agent"], "B": ["baseline"]}},
            # no reason; the agent correctly declined, the baseline answered
            "q2": {"letters": {"A": ["baseline"]}},
            # a reason exists; the agent missed it
            "q3": {"letters": {"A": ["baseline"]}},
        }
        grades = {"q1": {"reason": "yes", "A": "correct", "B": "what_only"},
                  "q2": {"reason": "no", "A": "what_only"},
                  "q3": {"reason": "yes", "A": "what_only"}}
        report = score_grades(key, grades)
        agent = report["systems"]["agent"]
        self.assertEqual(agent["answer_precision"]["value"], 1.0)
        self.assertEqual(agent["missed_reason_rate"]["value"], 0.5)
        self.assertEqual(agent["abstention_accuracy"]["value"], 1.0)
        self.assertEqual(report["systems"]["baseline"]["answer_precision"]["value"], 0.0)
        self.assertEqual(report["systems"]["always_abstain"]["reason_recall"]["value"], 0.0)
        self.assertAlmostEqual(report["reason_prevalence"]["value"], 0.667, places=3)

    def test_unsure_and_ungraded_are_left_out(self):
        key = {"q1": {"letters": {}}, "q2": {"letters": {}}}
        report = score_grades(key, {"q1": {"reason": "unsure"}, "q2": {}})
        self.assertEqual((report["graded"], report["unsure"]), (0, 1))


class WilsonTest(unittest.TestCase):
    def test_interval_brackets_the_estimate(self):
        ci = wilson(26, 30)
        self.assertTrue(ci["low"] < ci["value"] < ci["high"])
        self.assertIsNone(wilson(0, 0))


if __name__ == "__main__":
    unittest.main()
