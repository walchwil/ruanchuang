"""Small opt-in provider check with invented classroom data and isolated archives.

Run: python test/live_classroom_learning.py [--web]
This makes paid calls using the configured classroom model; --web also exercises public search.
"""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from types import SimpleNamespace
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "knowledge_tree")]

from skill.text_models import create_text_client, classroom_model
from knowledge_tree.learning_qa import LearningQASystem
from run.api import knowledge as gateway
from run.api.gateway_schemas import KnowledgeTreeQARequest
from run.services.knowledge_questions import KnowledgeQuestionStore, _hash
from fastapi import BackgroundTasks, Response
from check_knowledge_learning_memory import TREE


def main():
    began = time.perf_counter()
    folder = Path(tempfile.mkdtemp(prefix="classroom-learning-live-", dir=ROOT / "data/test"))
    client = create_text_client(timeout=60)
    calls = []
    class ObservedModel:
        def __init__(self): self.responses = self
        def create(self, **kwargs):
            call_started = time.perf_counter()
            result = client.responses.create(**kwargs)
            calls.append({"model": kwargs["model"], "usage": result.usage.model_dump() if result.usage else None,
                "response_schema": kwargs.get("text", {}).get("format", {}).get("name"),
                "stage": report["stage"], "latency_ms": round((time.perf_counter() - call_started) * 1000),
                "context_chars": len(json.dumps(kwargs["input"], ensure_ascii=False)) + len(kwargs.get("instructions", ""))})
            return result
    model = ObservedModel()
    def clients(qa): qa.llm_client = qa.callback_client = model
    store = KnowledgeQuestionStore(folder / "questions")
    report = {"model": classroom_model(), "samples": [], "calls": calls, "business_data": "invented fixture",
        "stage": "prepare"}
    try:
        with patch.dict(os.environ, {"LEARNING_DB_DISABLE": "1", "KNOWLEDGE_TREE_EMBEDDING_MODE": "hash"}), \
                patch.object(LearningQASystem, "_init_llm_client", clients):
            qa = LearningQASystem(chroma_path=str(folder / "chroma"), owned=True)
        qa.qa_search.add_documents([TREE["children"][1]["content"]], [{"userId": 1, "mapId": 1,
            "rootId": "root", "nodeId": "coherence", "indexRevision": _hash(TREE)}], ["coherence"])
        profile = SimpleNamespace(model_dump=lambda **_: {"style_guidance": "先直答，简短解释，保留必要条件。", "profile_revision": 1})
        with patch.dict(os.environ, {"LEARNING_DB_DISABLE": "1"}), patch.object(gateway, "QUESTION_JOBS", store), \
                patch.object(gateway, "_kt_get_or_create_session", return_value=qa), \
                patch("run.services.classroom_context.require_owned_record", return_value={"map_json": TREE}), \
                patch("run.services.classroom_context.prepare_personalization", return_value=profile):
            first = KnowledgeTreeQARequest(sessionId="live_fixture", userId=1, treeId="root", mapId=1,
                nodeId="interference", requestId="first", answerMode="callback", query="频率一样就能看到稳定的条纹吧？")
            report["stage"] = "first_answer"
            response = gateway.knowledge_tree_qa_ask(first, BackgroundTasks(), Response())["data"]
            report["samples"].append(response)
            report["stage"] = "background_analysis"
            gateway._complete_knowledge_question_analysis(store.accept(first.model_dump()))
            second = first.model_copy(update={"client_request_id": "second", "node_id": "coherence",
                "parent_turn_id": "first", "query": "那为什么？"})
            report["stage"] = "short_followup"
            report["samples"].append(gateway.knowledge_tree_qa_ask(second, BackgroundTasks(), Response())["data"])
            if "--web" in sys.argv:
                report["stage"] = "public_search"
                third = second.model_copy(update={"client_request_id": "public_source", "parent_turn_id": "second",
                    "save_analysis": False, "query": "请联网核查杨氏1801年关于光的论文原始出处，给出准确标题与可点击来源。"})
                web = gateway.knowledge_tree_qa_ask(third, BackgroundTasks(), Response())["data"]
                report["samples"].append(web)
                assert any(row["tool"] == "search_web" and row["status"] == "ok" for row in web["agentTrace"]), "No successful live search"
                assert any(row.get("url") and row["url"] in web["answer"] for row in web["memorySources"]), "No retrieved URL cited in the live answer"
        assert report["samples"][0]["runtime"] == "langgraph"
        assert report["samples"][0]["receiptId"] in report["samples"][1]["learningMemory"]["episode_refs"]
        assert any(row["response_schema"] == "learning_episode" for row in calls)
        report.update(status="completed", stage="complete")
        report["total_tokens"] = sum((row["usage"] or {}).get("total_tokens", 0) for row in calls)
        for index, sample in enumerate(report["samples"], 1):
            print(json.dumps({"sample": index, "answer": sample["answer"], "runtime": sample["runtime"],
                "action": sample.get("teachingAction"), "trace": sample["agentTrace"], "learningMemory": sample["learningMemory"]}, ensure_ascii=False))
        print("MODEL_CALLS", len(calls), "TOTAL_TOKENS", report["total_tokens"])
    except Exception as error:
        report.update(status="failed", error_type=type(error).__name__, http_status=getattr(error, "status_code", None))
        print("LIVE_CHECK_FAILED", report["stage"], report["error_type"], report["http_status"])
        detail = str(error.__cause__ or error.__context__ or error)
        for key, value in os.environ.items():
            if value and any(label in key.upper() for label in ("KEY", "TOKEN", "PASSWORD", "SECRET")):
                detail = detail.replace(value, "<redacted>")
        report["error_detail"] = detail[:1600]
        print("ERROR_DETAIL", report["error_detail"])
        return 1
    finally:
        report["fixture_elapsed_ms"] = round((time.perf_counter() - began) * 1000)
        (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print("REPORT", folder / "report.json")
        client.close()
        from chromadb.api.client import SharedSystemClient
        for system in list(SharedSystemClient._identifier_to_system.values()): system.stop()
        SharedSystemClient.clear_system_cache()


if __name__ == "__main__": raise SystemExit(main())
