"""The Anthropic adapter: neutral conversation to wire format."""
import unittest

from archaeology.agent import TOOLS
from archaeology.models import _anthropic_turns, _require

NEUTRAL = [
    {"role": "user", "text": "Why?"},
    {"role": "assistant", "text": "", "tool_calls": [
        {"id": "t1", "name": "read_commit", "args": {"sha": "a" * 40}},
        {"id": "t2", "name": "blame_lines", "args": {}}]},
    {"role": "tool", "results": [{"id": "t1", "content": "{}"}, {"id": "t2", "content": "[]"}]},
]


class AnthropicTranslationTest(unittest.TestCase):
    def test_tool_results_are_grouped_into_one_user_turn(self):
        turns = _anthropic_turns(NEUTRAL)
        self.assertEqual([t["role"] for t in turns], ["user", "assistant", "user"])
        self.assertEqual(len(turns[2]["content"]), 2)
        self.assertEqual({b["type"] for b in turns[2]["content"]}, {"tool_result"})

    def test_tool_calls_become_tool_use_blocks_carrying_their_id(self):
        blocks = _anthropic_turns(NEUTRAL)[1]["content"]
        self.assertEqual([b["type"] for b in blocks], ["tool_use", "tool_use"])
        self.assertEqual([b["id"] for b in blocks], ["t1", "t2"])
        self.assertEqual(blocks[0]["input"], {"sha": "a" * 40})

    def test_an_empty_assistant_text_adds_no_text_block(self):
        self.assertNotIn("text", {b["type"] for b in _anthropic_turns(NEUTRAL)[1]["content"]})


class ToolSchemaTest(unittest.TestCase):
    def test_every_tool_declares_a_schema_the_api_can_read(self):
        for tool in TOOLS:
            self.assertEqual(set(tool), {"name", "description", "parameters"})
            self.assertEqual(tool["parameters"]["type"], "object")
            self.assertIn("properties", tool["parameters"])


class KeyTest(unittest.TestCase):
    def test_a_missing_key_is_reported_by_name_not_as_a_crash(self):
        import os
        saved = os.environ.pop("ANTHROPIC_API_KEY", None)
        try:
            with self.assertRaises(RuntimeError) as caught:
                _require("ANTHROPIC_API_KEY")
            self.assertIn("ANTHROPIC_API_KEY", str(caught.exception))
        finally:
            if saved is not None:
                os.environ["ANTHROPIC_API_KEY"] = saved


class APIErrorTest(unittest.TestCase):
    def test_the_apis_own_explanation_is_kept(self):
        import io
        import tempfile
        import urllib.error
        from unittest import mock

        from archaeology.models import ModelAPIError, _post

        body = io.BytesIO(b'{"type":"error","error":{"message":"Your credit balance is too low"}}')
        refusal = urllib.error.HTTPError("u", 400, "Bad Request", {}, body)
        with tempfile.TemporaryDirectory() as cache, \
                mock.patch("urllib.request.urlopen", side_effect=refusal):
            with self.assertRaises(ModelAPIError) as caught:
                _post("https://example.invalid/v1", {}, {"x": 1}, cache)
        self.assertIn("credit balance is too low", str(caught.exception))
