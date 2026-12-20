import unittest

from archaeology.llm_grader import agreement, grade_item, render

ITEM = {
    "id": "q1", "repo": "o/r", "path": "a.py", "start": 2, "end": 3,
    "code": [{"n": 1, "text": "x = 1", "asked": False},
             {"n": 2, "text": "y = 2", "asked": True}],
    "history": [{"sha": "abcdef0123" + "0" * 30, "lines_owned": 2, "date": "2024-01-01",
                 "subject": "Cap retries", "body": "Retries looped forever because the counter reset.",
                 "pull": "7", "pr_checked": True, "pr_body": "", "reviews": [
                     {"author": "someone", "body": "nice"}]}],
    "outputs": [{"letter": "A", "text": "Cap retries", "quotes": [{"sha": "abcdef01", "quote": "Cap retries"}]}],
}


def scripted(*replies):
    """A model that returns the given tool calls in order, recording each prompt."""
    seen = []

    def call(system, messages, tools):
        seen.append((system, messages[-1]["text"]))
        name, args = replies[len(seen) - 1]
        return {"text": "", "tool_calls": [{"id": "t", "name": name, "args": args}]}, 10

    call.seen = seen
    return call


class GraderTest(unittest.TestCase):
    def test_step_one_never_sees_the_answers(self):
        model = scripted(("record_reason", {"reason": "yes", "sha": "abcdef01",
                                            "quote": "the counter reset", "critique": "c"}),
                         ("record_marks", {"marks": [{"letter": "A", "mark": "what_only",
                                                      "critique": "only what"}]}))
        grade, detail, spent = grade_item(ITEM, model)
        self.assertNotIn("Answer A", model.seen[0][1])
        self.assertIn("Answer A", model.seen[1][1])
        self.assertEqual((grade["reason"], grade["A"], spent), ("yes", "what_only", 20))
        self.assertTrue(grade["reason_sha"].startswith("abcdef01"))
        self.assertTrue(detail["quote_found"])

    def test_paraphrased_quote_is_flagged(self):
        model = scripted(("record_reason", {"reason": "yes", "quote": "it looped", "critique": "c"}),
                         ("record_marks", {"marks": []}))
        _, detail, _ = grade_item(ITEM, model)
        self.assertFalse(detail["quote_found"])

    def test_invalid_mark_is_left_blank(self):
        model = scripted(("record_reason", {"reason": "no", "critique": "c"}),
                         ("record_marks", {"marks": [{"letter": "A", "mark": "great", "critique": ""}]}))
        grade, _, _ = grade_item(ITEM, model)
        self.assertNotIn("A", grade)

    def test_render_tags_who_wrote_what(self):
        text = render(ITEM)
        self.assertIn("[developer] commit message", text)
        self.assertIn("[anyone] review comments", text)
        self.assertIn(">>", text)


class AgreementTest(unittest.TestCase):
    def test_perfect_and_chance_agreement(self):
        a = {"1": {"reason": "yes", "A": "correct"}, "2": {"reason": "no", "A": "wrong"}}
        self.assertEqual(agreement(a, a)["step1"]["kappa"], 1.0)
        b = {"1": {"reason": "no", "A": "wrong"}, "2": {"reason": "yes", "A": "correct"}}
        self.assertEqual(agreement(a, b)["step1"]["agreement"], 0.0)


if __name__ == "__main__":
    unittest.main()
