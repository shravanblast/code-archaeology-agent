"""v5's reason gate: it blocks only when no reason is recorded, and never breaks the agent."""
import unittest

from archaeology.gate import GATE_TOOL, check_reason, gated


def gate_model(coverage=None, fail=False):
    def caller(system, messages, tools):
        assert tools == [GATE_TOOL]
        assert "Draft answer" not in messages[0]["text"]     # the gate never sees a draft
        if fail:
            raise TimeoutError("slow")
        calls = [] if coverage is None else [{"id": "g", "name": "record_gate",
                                              "args": {"coverage": coverage, "explanation": "why"}}]
        return {"text": "", "tool_calls": calls}, 7
    return caller


def agent_result():
    return {"stop": "answer", "kind": "answer", "text": "because", "tokens": 10}


class GateTest(unittest.TestCase):
    def test_none_abstains_without_running_the_agent(self):
        ran = []
        result = gated("code and history", gate_model("none"), lambda: ran.append(1))
        self.assertEqual(ran, [])
        self.assertEqual(result["kind"], "abstain")
        self.assertEqual(result["stop"], "gate")
        self.assertEqual(result["tokens"], 7)
        self.assertTrue(result["text"].startswith("No recorded reason"))

    def test_some_and_most_let_the_agent_answer(self):
        for coverage in ("some", "most"):
            result = gated("view", gate_model(coverage), agent_result)
            self.assertEqual(result["kind"], "answer")
            self.assertEqual(result["gate"]["coverage"], coverage)
            self.assertEqual(result["tokens"], 17)          # gate tokens are counted

    def test_a_failing_or_silent_gate_lets_the_agent_run(self):
        self.assertEqual(check_reason("view", gate_model(fail=True))[0], "most")
        self.assertEqual(check_reason("view", gate_model(None))[0], "most")
        self.assertEqual(gated("view", gate_model(fail=True), agent_result)["kind"], "answer")


if __name__ == "__main__":
    unittest.main()
