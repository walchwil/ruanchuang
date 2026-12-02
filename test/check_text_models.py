"""Text-provider configuration checks; --live runs a small controlled classroom scenario."""
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from skill.text_models import create_text_client, text_model, classroom_model


class TextModelCheck(unittest.TestCase):
    def test_classroom_selection_does_not_change_pdf_or_chat_model(self):
        with patch.dict(os.environ, {"LLM_MODEL": "pdf-fixture", "LLM_CHAT_MODEL": "chat-fixture",
                "LLM_CLASSROOM_MODEL": "classroom-fixture"}):
            self.assertEqual(classroom_model(), "classroom-fixture")
            self.assertEqual(text_model(), "pdf-fixture")
            self.assertEqual(text_model(chat=True), "chat-fixture")

    def test_main_and_chat_follow_explicit_root_config(self):
        with patch.dict(os.environ, {"LLM_MODEL": "main-fixture", "LLM_CHAT_MODEL": "chat-fixture", "LLM_API_KEY": "fixture-main",
                "LLM_CHAT_API_KEY": "fixture-chat", "LLM_BASE_URL": "https://example.org/v1", "LLM_CHAT_BASE_URL": "https://example.org/chat/v1"}):
            for chat, expected in ((False, "main-fixture"), (True, "chat-fixture")):
                self.assertEqual(text_model(chat=chat), expected)
                client = create_text_client(chat=chat)
                self.assertEqual(client.api_key, "fixture-chat" if chat else "fixture-main")
                self.assertEqual(str(client.base_url), "https://example.org/chat/v1/" if chat else "https://example.org/v1/")
                self.assertEqual(client.max_retries, 0)
                self.assertEqual(client.timeout.connect, 10)
                client.close()

    def test_qwen_does_not_silently_return_as_text_fallback(self):
        with patch.dict(os.environ, {"LLM_MODEL": "qwen-plus", "LLM_CHAT_MODEL": ""}):
            with self.assertRaises(RuntimeError): text_model()
            with self.assertRaises(RuntimeError): text_model(chat=True)

    def test_all_text_generation_modules_share_main_config(self):
        import importlib
        for name in ("knowledge_tree_generator", "lecture_handout_generator", "elite_ideas_extractor", "daily_briefing_generator", "pdf_processor"):
            module = importlib.import_module("skill." + name)
            self.assertEqual(module.MODEL_NAME, text_model())
            self.assertEqual(module.client.api_key, os.environ["LLM_API_KEY"])
            self.assertEqual(module.client.max_retries, 0)


def live():
    from run.services.knowledge_questions import KnowledgeQuestionStore
    from run.services.classroom_agent import ClassroomAgent
    from run.services import classroom_agent as module
    folder = Path(tempfile.mkdtemp(prefix="classroom-text-live-", dir=ROOT / "data/test"))
    store = KnowledgeQuestionStore(folder)
    request = {"session_id": "controlled-live", "user_id": 1, "tree_id": "fixture", "node_id": "bayes", "node_title": "贝叶斯后验",
        "query": "那这里怎么算，和前面那个啥关系？请把这个理解存到今日回顾，别联网。", "answer_mode": "callback", "client_request_id": "controlled-live"}
    identity = store.accept(request)
    path, job = store._read(identity)
    client = create_text_client(timeout=60)
    agent = ClassroomAgent(path, job, identity, SimpleNamespace(llm_client=client))
    def memories(*args):
        return {"items": [{"source_id": "question:fixture", "kind": "question", "id": "fixture", "title": "条件概率",
            "text": "前序问题：能否把条件概率直接反过来？前序回答：P(A|B)一般不等于P(B|A)，还取决于先验与B的总体概率。"}], "unavailable": []}
    saves = []
    def append(*args):
        saves.append(args[3].model_dump())
        return {"status": "saved", "version": 1, "card_id": "fixture-only"}
    try:
        with patch.object(module, "recall_memory", memories), patch.object(module, "append_daily_brief", append), \
                patch.object(module, "search_public_web", side_effect=AssertionError("No web expected")):
            def generate(payload):
                answer = agent.answer(request["query"], [], ["P(A)=0.2，P(B|A)=0.8，P(B|非A)=0.1。求P(A|B)。"],
                    "当前节点：贝叶斯后验；前序课堂讨论：条件概率的方向。")
                return {"query": payload["query"], "answer": answer, **agent.metadata()}
            answer = store.run(identity, generate)["answer"]
            store.deliver_brief(identity)
        report = {"status": "completed", "real_cloud_model": classroom_model(), "answer": answer, "metadata": agent.metadata(),
            "saved_notes": saves, "brief_status": store.brief_status(identity), "model_calls": agent.state["rounds"],
            "tools": "controlled fixture; no business SQL writes"}
        (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps(report, ensure_ascii=False))
        print("REPORT", folder / "report.json")
        assert agent.state["initial_recall_done"] and saves, "Workflow did not retrieve/save as requested"
    except Exception as error:
        print("LIVE_MODEL_FAILED", type(error).__name__, getattr(error, "status_code", None))
        detail = str(getattr(error, "body", ""))
        for key, value in os.environ.items():
            if value and any(label in key.upper() for label in ("KEY", "TOKEN", "PASSWORD", "SECRET")):
                detail = detail.replace(value, "<redacted>")
        print("ERROR_DETAIL", detail[:1600])
        print("CHECKPOINT", folder)
        return 1
    finally: client.close()
    return 0


if __name__ == "__main__":
    if "--live" in sys.argv: raise SystemExit(live())
    unittest.main()
