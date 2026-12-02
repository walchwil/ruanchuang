"""Exercise the actual SDK wire format through a local mock transport."""
import json
from pathlib import Path
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
import httpx2
from openai import OpenAI
from responses_fixture import response_fixture
from skill.responses_api import response_request, response_message, response_text


class ResponsesProtocolCheck(unittest.TestCase):
    def client(self, replies):
        requests = []
        def handle(request):
            self.assertEqual(request.url.path, "/v1/responses")
            requests.append(json.loads(request.content))
            return httpx2.Response(200, json=replies.pop(0).model_dump(mode="json", exclude_none=True))
        client = OpenAI(api_key="offline-fixture", base_url="https://example.invalid/v1",
            http_client=httpx2.Client(transport=httpx2.MockTransport(handle)), max_retries=0)
        self.addCleanup(client.close)
        return client, requests

    def test_native_tool_roundtrip_preserves_reasoning_and_instructions(self):
        from run.services.classroom_agent import GRAPH_TOOLS
        from knowledge_tree.learning_memory import strict_json_schema
        from run.services.classroom_agent import ClassroomTeachingReply
        reasoning = {"type": "reasoning", "id": "rs_fixture", "summary": [], "encrypted_content": "opaque-fixture"}
        call = SimpleNamespace(id="call_fixture", function=SimpleNamespace(name="search_web",
            arguments=json.dumps({"query": "coherence", "reason": "missing_evidence"})))
        client, sent = self.client([response_fixture(calls=[call], reasoning=[reasoning]),
            response_fixture({"answer": "相位差须稳定", "recap": None, "teaching_action": "explain"})])
        history = [{"role": "system", "content": "课堂职责"}, {"role": "system", "content": "表达约束"},
            {"role": "user", "content": "为什么"}]
        arguments = {"model": "fixture", "store": False, "include": ["reasoning.encrypted_content"],
            "tools": GRAPH_TOOLS, "text": {"format": {"type": "json_schema", "name": "classroom_teaching_reply",
                "strict": True, "schema": strict_json_schema(ClassroomTeachingReply)}}}
        first = client.responses.create(**arguments, **response_request(history))
        history.extend([response_message(first), {"role": "tool", "tool_call_id": "call_fixture",
            "content": json.dumps({"items": [], "unavailable": ["web_search"]})}])
        final = client.responses.create(**arguments, **response_request(history))
        self.assertIn("相位差", response_text(final))
        for request in sent:
            self.assertEqual(request["instructions"], "课堂职责\n\n表达约束")
            self.assertFalse(any(row.get("role") == "system" for row in request["input"]))
            self.assertFalse(request["store"])
            self.assertNotIn("messages", request)
            self.assertNotIn("response_format", request)
            self.assertEqual(request["tools"][1]["name"], "search_web")
            self.assertNotIn("function", request["tools"][1])
        self.assertEqual(sent[1]["input"][1], reasoning)
        self.assertEqual(sent[1]["input"][2]["call_id"], "call_fixture")
        self.assertEqual(sent[1]["input"][3]["type"], "function_call_output")
        self.assertEqual(sent[1]["input"][3]["call_id"], "call_fixture")

    def test_old_journal_and_native_items_can_both_be_replayed(self):
        request = response_request([{"role": "assistant", "content": None, "tool_calls": [
            {"id": "old_call", "function": {"name": "recall_learning_memory", "arguments": "{}"}}]},
            {"role": "tool", "tool_call_id": "old_call", "content": "{}"},
            {"type": "function_call_output", "call_id": "native_call", "output": "{}"}])
        self.assertEqual([row["type"] for row in request["input"]],
            ["function_call", "function_call_output", "function_call_output"])
        self.assertEqual(request["input"][0]["call_id"], "old_call")

    def test_screenshot_sends_native_image_blocks(self):
        from skill import screenshot_analyzer as screenshots
        client, sent = self.client([response_fixture('{"best_match": null}')])
        with patch.object(screenshots, "client", client), patch.object(screenshots, "load_all_notes_context",
                return_value=[{"title": "光学", "content": "相干条件"}]):
            result = screenshots.analyze_screenshot_bytes(b"fixture-image")
        self.assertEqual(result["status"], "success")
        blocks = sent[0]["input"][0]["content"]
        self.assertEqual(blocks[0]["type"], "input_text")
        self.assertEqual(blocks[1]["type"], "input_image")
        self.assertTrue(blocks[1]["image_url"].startswith("data:image/jpeg;base64,"))
        self.assertTrue(sent[0]["instructions"])

    def test_incomplete_refusal_and_empty_output_are_rejected(self):
        for response in (response_fixture("partial", status="incomplete"),
                response_fixture(refusal="refused"), response_fixture(" ")):
            with self.subTest(status=response.status), self.assertRaises(RuntimeError):
                response_text(response)


if __name__ == "__main__": unittest.main()
