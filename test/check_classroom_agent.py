"""Real SQL/HTTP plus deterministic tool-model checks; no cloud calls or user data."""
from datetime import datetime
import json
import os
from pathlib import Path
import sys
import tempfile
from types import SimpleNamespace
import unittest
from unittest.mock import patch
from responses_fixture import response_fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "Learning_DB-master"), str(ROOT / "test")]


def call(name, args, identity):
    return SimpleNamespace(id=identity, function=SimpleNamespace(name=name, arguments=json.dumps(args)))


def final(answer, summary=None, sources=None):
    return {"answer": answer, "recap": {"summary": summary, "source_ids": sources or ["current_node"]} if summary is not None else None}


class Model:
    def __init__(self, replies):
        self.replies, self.requests = list(replies), []
        self.responses = self

    def create(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs)))
        reply = self.replies.pop(0)
        if isinstance(reply, Exception): raise reply
        if hasattr(reply, "output"): return reply
        if isinstance(reply, str) and kwargs.get("text"):
            reply = final(reply)
        return response_fixture(reply if not isinstance(reply, list) else None,
            calls=reply if isinstance(reply, list) else [])


class ClassroomAgentCheck(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.files = tempfile.TemporaryDirectory(prefix="classroom-agent-", dir=ROOT / "data/test")
        os.environ["DATABASE_URL"] = "sqlite:///" + (Path(cls.files.name) / "memory.sqlite").as_posix()
        from trusted_client import TestClient
        from main import app
        from database import engine, SessionLocal, UserInformation, EliteIdeaSnapshot
        cls.engine = engine
        cls.context = TestClient(app)
        cls.client = cls.context.__enter__()
        with SessionLocal() as db:
            db.add_all([UserInformation(id=i, email=f"agent-{i}") for i in (1, 2)])
            db.add_all([EliteIdeaSnapshot(id=f"elite{i}", user_id=i, created_at=datetime(2026, 1, 1),
                title="贝叶斯更新", category="概率", description=f"account{i} prior and likelihood", instances=[]) for i in (1, 2)])
            db.commit()

    @classmethod
    def tearDownClass(cls):
        cls.context.__exit__(None, None, None)
        cls.engine.dispose()
        cls.files.cleanup()

    def transport(self, url):
        client = self.client
        class Transport:
            def __enter__(self): return self
            def __exit__(self, *args): pass
            def post(self, url, **kwargs):
                kwargs.pop("timeout", None)
                return client.post("/api/v1/" + url.split("/api/v1/")[1], **kwargs)
        return Transport()

    def append_body(self, identity="a", owner=1):
        return {"user_id": owner, "request_id": identity * 64, "target_date": "2026-10-08",
            "summary": "贝叶斯连接：先验乘似然，再归一化。", "sources": [{"source_id": "elite:elite1"}],
            "created_at": "2026-10-08T01:00:00Z"}

    def test_sql_search_scope_and_nonrecent_recall(self):
        for owner in (1, 2):
            response = self.client.post("/api/v1/classroom/memory/search", json={"user_id": owner,
                "query": "贝叶斯", "kinds": ["elite"]})
            self.assertEqual(response.status_code, 200, response.text)
            items = response.json()["items"]
            self.assertEqual([r["id"] for r in items], [f"elite{owner}"])
            self.assertIn(f"account{owner}", items[0]["text"])
        result = self.client.post("/api/v1/classroom/memory/search", json={"user_id": 1, "query": "%_'"}).json()
        self.assertEqual(result["items"], [])

    def test_sql_recall_respects_request_time_boundary(self):
        body = {"user_id": 2, "query": "贝叶斯", "kinds": ["elite"]}
        prior = self.client.post("/api/v1/classroom/memory/search", json={**body, "before": "2026-01-01T00:00:00Z"})
        self.assertEqual(prior.status_code, 200, prior.text)
        self.assertEqual(prior.json()["items"], [])
        later = self.client.post("/api/v1/classroom/memory/search", json={**body, "before": "2026-01-01T08:00:01+08:00"})
        self.assertEqual([item["id"] for item in later.json()["items"]], ["elite2"])

    def test_old_relevant_memory_survives_more_than_one_candidate_page(self):
        from database import SessionLocal, EliteIdeaSnapshot
        with SessionLocal() as db:
            db.add(EliteIdeaSnapshot(id="old-relevant", user_id=1, created_at=datetime(2020, 1, 1), title="先验与后验",
                category="概率", description="prior likelihood posterior", instances=[]))
            db.add_all([EliteIdeaSnapshot(id=f"recent-distractor-{i}", user_id=1, created_at=datetime(2026, 1, 1),
                title="先验概述", category="概率", description="无关内容", instances=[]) for i in range(30)])
            db.commit()
        try:
            result = self.client.post("/api/v1/classroom/memory/search", json={"user_id": 1, "query": "先验 后验", "kinds": ["elite"], "limit": 1})
            self.assertEqual(result.status_code, 200, result.text)
            self.assertEqual(result.json()["items"][0]["id"], "old-relevant")
        finally:
            with SessionLocal() as db:
                db.query(EliteIdeaSnapshot).filter(EliteIdeaSnapshot.id.like("recent-distractor-%") | (EliteIdeaSnapshot.id == "old-relevant")).delete(synchronize_session=False)
                db.commit()

    def test_brief_retry_addition_edit_preservation_and_deleted_receipt(self):
        from database import SessionLocal, KnowledgeCardSnapshot, ClassroomBriefEntry
        body = self.append_body("b")
        first = self.client.post("/api/v1/classroom/brief/append", json=body)
        self.assertEqual(first.status_code, 200, first.text)
        self.assertEqual(self.client.post("/api/v1/classroom/brief/append", json=body).json(), first.json())
        self.assertEqual(self.client.post("/api/v1/classroom/brief/append", json={**body, "summary": "changed"}).status_code, 409)
        card_id = first.json()["card_id"]
        with SessionLocal() as db:
            card = db.get(KnowledgeCardSnapshot, card_id)
            card.raw_json = {**card.raw_json, "user_reflect": "用户的原始思考"}
            db.commit()
        second = self.client.post("/api/v1/classroom/brief/append", json=self.append_body("c"))
        self.assertEqual(second.status_code, 200, second.text)
        card = self.client.get(f"/api/v1/knowledge-cards/{card_id}", params={"user_id": 1}).json()
        self.assertEqual(card["raw_json"]["user_reflect"], "用户的原始思考")
        self.assertEqual(card["raw_json"]["key_concepts"].count(body["summary"]), 2)
        with SessionLocal() as db:
            self.assertEqual(db.query(ClassroomBriefEntry).filter_by(user_id=1, card_id=card_id).count(), 2)
            db.delete(db.get(KnowledgeCardSnapshot, card_id)); db.commit()
        self.assertEqual(self.client.post("/api/v1/classroom/brief/append", json=body).status_code, 410)
        self.assertEqual(self.client.post("/api/v1/classroom/brief/append", json=self.append_body("d")).status_code, 410)

    def test_recap_timestamp_and_calendar_use_the_same_day_near_midnight(self):
        from run.services import classroom_agent as module
        sources = [{"source_id": "current_node", "title": "当前节点"}]
        with patch.object(module, "requests_session_for_url", self.transport):
            result = module.append_daily_brief(1, "midnight", "2026-10-08T00:30:00+08:00",
                module.AppendArgs(summary="午夜前后的课堂回顾", source_ids=["current_node"]), sources)
        self.assertEqual(result["target_date"], "2026-10-07")
        card = self.client.get(f"/api/v1/knowledge-cards/{result['card_id']}", params={"user_id": 1}).json()
        self.assertEqual(card["created_at"], "2026-10-07T16:30:00")
        dates = self.client.get("/api/v1/knowledge-cards/calendar/dates",
            params={"user_id": 1, "start_date": "2026-10-07", "end_date": "2026-10-08"}).json()
        self.assertIn("2026-10-07", dates)
        invalid = {**self.append_body("e"), "created_at": "2026-10-08T00:30:00+08:00"}
        self.assertEqual(self.client.post("/api/v1/classroom/brief/append", json=invalid).status_code, 422)

    def test_semantic_recall_skips_foreign_deleted_and_stale_before_valid_hits(self):
        from fastapi import HTTPException
        from run.services import classroom_agent as module
        from run.services.knowledge_questions import _hash
        document = {"title": "贝叶斯有效概念"}
        metadatas = [{"userId": 2, "mapId": 9}, {"userId": 1, "mapId": 1},
            {"userId": 1, "mapId": 2, "indexRevision": "stale"},
            {"userId": 1, "mapId": 3, "indexRevision": _hash(document)}]
        qa = SimpleNamespace(retrieve_qa_context=lambda *args, **kwargs: {
            "documents": ["foreign", "deleted", "stale", "valid"], "metadatas": metadatas,
            "ids": ["foreign", "deleted", "stale", "valid"]})
        verified = []
        def record(resource, identity, owner):
            verified.append(identity)
            self.assertEqual(owner, 1)
            if identity == 1: raise HTTPException(404, "Deleted map")
            return {"map_json": document}
        with patch.object(module, "requests_session_for_url", self.transport), patch.object(module, "require_owned_record", record):
            result = module.recall_memory(1, module.RecallArgs(query="概念无匹配", kinds=["tree"]), qa)
        self.assertEqual(verified, [1, 2, 3])
        self.assertEqual([r["source_id"] for r in result["items"]], ["tree:valid"])
        self.assertEqual(result["unavailable"], [])

    def test_supplementary_course_recall_preserves_formula_and_conditions(self):
        from run.services import classroom_agent as module
        from run.services.knowledge_questions import _hash
        document = {"title": "相干条件"}
        formula = "I=I1+I2+2sqrt(I1 I2)cos(delta)\n适用条件：相位差稳定。"
        qa = SimpleNamespace(retrieve_qa_context=lambda *args, **kwargs: {
            "documents": ["无关背景" * 600 + "\n\n" + formula],
            "metadatas": [{"userId": 1, "mapId": 1, "indexRevision": _hash(document)}], "ids": ["coherence"]})
        with patch.object(module, "requests_session_for_url", self.transport), \
                patch.object(module, "require_owned_record", return_value={"map_json": document}):
            result = module.recall_memory(1, module.RecallArgs(query="相位差稳定", kinds=["tree"]), qa)
        self.assertIn(formula, result["items"][0]["text"])

    def test_tool_budget_finishes_without_another_execution(self):
        from run.services import classroom_agent as module
        model = Model([[call("recall_learning_memory", {"query": "贝叶斯", "kinds": ["elite"]}, f"r{i}") for i in range(6)],
            "根据已检索的学习记忆给出最终解释。"])
        agent, _, _ = self.make_agent(model, "budget")
        with patch.object(module, "recall_memory", return_value={"items": [], "unavailable": []}) as recall:
            agent.answer("它", [], [], "结构")
        self.assertEqual(recall.call_count, 7)  # One workflow seed, followed by six model-selected reads.
        self.assertEqual(agent.state["calls"], 6)
        self.assertNotIn("tools", model.requests[-1])

    def make_agent(self, model, identity="runtime", owner=2):
        from run.services.knowledge_questions import KnowledgeQuestionStore
        from run.services.classroom_agent import ClassroomAgent
        store = KnowledgeQuestionStore(Path(self.files.name) / identity)
        request = {"session_id": identity, "query": "它跟前面有什么关系？", "user_id": owner, "tree_id": "root",
            "node_id": "bayes", "node_title": "贝叶斯", "answer_mode": "callback", "client_request_id": identity, "save_analysis": False}
        job_id = store.accept(request)
        path, job = store._read(job_id)
        return ClassroomAgent(path, job, job_id, SimpleNamespace(llm_client=model)), store, job_id

    def test_graph_search_records_reason_and_returns_url_evidence_to_model(self):
        from run.services import classroom_agent as module
        model = Model([[call("search_web", {"query": "杨氏1801原始论文", "reason": "original_source"}, "public-source")],
            final("原始出处见 https://example.org/young。")])
        agent, _, _ = self.make_agent(model, "graph-web-source")
        evidence = {"items": [{"source_id": "https://example.org/young", "url": "https://example.org/young",
            "title": "Young original paper", "text": "Original-source fixture."}], "unavailable": []}
        with patch.object(module, "recall_memory", return_value={"items": [], "unavailable": []}), \
                patch.object(module, "search_public_web", return_value=evidence) as search:
            agent.answer("论文原始出处", [], [], "光学课程")
        self.assertEqual(search.call_args.args[0].reason, "original_source")
        self.assertEqual(agent.metadata()["agent_trace"][-1]["reason"], "original_source")
        self.assertIn("https://example.org/young", model.requests[-1]["input"][-1]["output"])
        self.assertEqual(agent.metadata()["runtime"], "langgraph")

    def test_durable_recall_tool_resume_and_no_repeated_model_call(self):
        from run.services import classroom_agent as module
        recall = call("recall_learning_memory", {"query": "贝叶斯", "kinds": ["elite"]}, "recall")
        model = Model([[recall], RuntimeError("interrupted model")])
        agent, store, job_id = self.make_agent(model)
        with patch.object(module, "requests_session_for_url", self.transport):
            with self.assertRaises(RuntimeError): agent.answer("它", [], [], "贝叶斯节点")
            self.assertEqual(agent.state["calls"], 1)
            resumed = Model(["根据 elite:elite2，贝叶斯更新是先验乘似然再归一化。"])
            rebuilt, _, _ = self.make_agent(resumed)
            answer = rebuilt.answer("它", [], [], "贝叶斯节点")
            self.assertIn("elite:elite2", answer)
            self.assertEqual(len(resumed.requests), 1)
            self.assertEqual(rebuilt.metadata()["agent_trace"][0]["result_count"], 1)
            self.assertIn("account2", resumed.requests[0]["input"][-1]["output"])
            never = Model([])
            rebuilt.qa.llm_client = never
            self.assertEqual(rebuilt.answer("它", [], [], "贝叶斯节点"), answer)

    def test_lost_write_ack_replays_program_write_without_another_model_call(self):
        from database import SessionLocal, ClassroomBriefEntry
        from run.services import classroom_agent as module
        import requests
        model = Model([final("从先验到后验的知识连接，来源 elite:elite2。", "贝叶斯更新连接先验与证据，应乘似然后归一化。", ["elite:elite2"])])
        agent, store, job_id = self.make_agent(model, "lost-write")
        original = module.append_daily_brief
        writes = []
        def lose_ack(*args):
            writes.append(original(*args))
            raise requests.Timeout("lost acknowledgement")
        with patch.object(module, "requests_session_for_url", self.transport):
            result = store.run(job_id, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
            with patch.object(module, "append_daily_brief", lose_ack):
                self.assertFalse(store.try_deliver_brief(job_id))
            self.assertEqual(store.result(job_id), result)
            self.assertEqual(store.brief_status(job_id), "pending")
            from run.services.knowledge_questions import KnowledgeQuestionStore
            rebuilt = KnowledgeQuestionStore(store.directory)
            with patch("run.services.knowledge_questions.requests_session_for_url", self.transport):
                rebuilt.replay(lambda _: self.fail("Recap replay must not regenerate an answer"))
            self.assertEqual(rebuilt.brief_status(job_id), "saved")
            self.assertFalse(rebuilt._pending_path(job_id, "brief_pending").exists())
            self.assertEqual(len(model.requests), 1)
            with SessionLocal() as db:
                self.assertEqual(db.query(ClassroomBriefEntry).filter_by(user_id=2, request_id=writes[0]["request_id"]).count(), 1)

    def test_model_write_is_rejected_before_execution(self):
        from run.services import classroom_agent as module
        model = Model([[call("append_daily_brief", {"summary": "伪造来源", "source_ids": ["elite:elite1"]}, "w")]])
        agent, _, _ = self.make_agent(model, "unknown-source")
        with patch.object(module, "requests_session_for_url", self.transport), patch.object(module, "append_daily_brief") as append:
            with self.assertRaises(ValueError): agent.answer("它", [], [], "结构")
            append.assert_not_called()
        self.assertFalse(agent.state["brief_saved"])

    def test_initial_recall_and_recap_need_only_one_model_response(self):
        from run.services import classroom_agent as module
        summary = "先验描述原来的判断，似然描述证据的支持程度，两者相乘并归一化得到后验。"
        model = Model([final("联系 elite:elite2：先验乘似然，再归一化。", summary, ["elite:elite2"])])
        agent, store, identity = self.make_agent(model, "single-response")
        with patch.object(module, "requests_session_for_url", self.transport), patch.object(module, "append_daily_brief") as append:
            result = store.run(identity, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
            append.assert_not_called()  # Generation/checkpointing cannot write a business recap.
        self.assertEqual(len(model.requests), 1)
        self.assertEqual(agent.state["calls"], 0)
        self.assertEqual(agent.state["trace"][0]["origin"], "workflow")
        self.assertTrue(model.requests[0]["instructions"])
        context = json.loads(model.requests[0]["input"][0]["content"])
        self.assertIn("account2", json.dumps(context["initial_learning_memory"]))
        self.assertEqual({tool["name"] for tool in model.requests[0]["tools"]}, {"recall_learning_memory", "search_web"})
        self.assertEqual(result["classroom_recap"]["summary"], summary)
        self.assertEqual([source["source_id"] for source in result["classroom_recap"]["sources"]], ["elite:elite2"])
        self.assertTrue(model.requests[0]["text"]["format"]["strict"])
        self.assertEqual(store.brief_status(identity), "pending")
        with patch.object(module, "requests_session_for_url", self.transport):
            self.assertTrue(store.deliver_brief(identity))
        self.assertEqual(store.brief_status(identity), "saved")
        self.assertEqual(len(model.requests), 1)

    def test_model_can_decline_recap_without_losing_the_answer_or_creating_a_write(self):
        from run.services import classroom_agent as module
        model = Model([final("你好，随时可以继续提问。")])
        agent, store, identity = self.make_agent(model, "no-recap")
        with patch.object(module, "requests_session_for_url", self.transport), patch.object(module, "append_daily_brief") as append:
            result = store.run(identity, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
            self.assertIsNone(result["classroom_recap"])
            self.assertEqual(store.brief_status(identity), "not_requested")
            self.assertFalse(store._pending_path(identity, "brief_pending").exists())
            self.assertTrue(store.deliver_brief(identity))
            append.assert_not_called()
        self.assertEqual(result["answer"], "你好，随时可以继续提问。")
        self.assertEqual(len(model.requests), 1)

    def test_summary_and_sources_are_model_selected_not_answer_prefixes(self):
        from run.services import classroom_agent as module
        answer = "解释背景。" * 250 + "关键结论：反向条件概率需要先验和归一化。"
        summary = "核心误解是把两个方向的条件概率当成一样；用先验和归一化连接它们。"
        model = Model([final(answer, summary, ["elite:elite2"])])
        agent, _, _ = self.make_agent(model, "semantic-summary")
        with patch.object(module, "requests_session_for_url", self.transport):
            self.assertEqual(agent.answer("它", [], [], "结构"), answer)
        recap = agent.metadata()["classroom_recap"]
        self.assertEqual(recap["summary"], summary)
        self.assertNotIn("elite:elite2", answer)
        self.assertEqual([source["source_id"] for source in recap["sources"]], ["elite:elite2"])
        self.assertNotIn("current_node", [source["source_id"] for source in recap["sources"]])
        self.assertEqual(len(model.requests), 1)

    def test_invalid_candidates_are_rejected_without_replanning_or_truncation(self):
        from run.services import classroom_agent as module
        cases = [
            {"summary": "不存在的来源", "source_ids": ["elite:foreign"]},
            {"summary": "重复来源", "source_ids": ["current_node", "current_node"]},
            {"summary": "过长" * 601, "source_ids": ["current_node"]},
            {"summary": "   ", "source_ids": ["current_node"]},
            {"summary": "缺少来源", "source_ids": []},
            {"summary": "试图指定账号", "source_ids": ["current_node"], "user_id": 1},
        ]
        for index, candidate in enumerate(cases):
            with self.subTest(index=index):
                model = Model([{"answer": "仍然可以交付的完整解释。", "recap": candidate}])
                agent, store, identity = self.make_agent(model, "invalid-candidate-" + str(index))
                with patch.object(module, "requests_session_for_url", self.transport), patch.object(module, "append_daily_brief") as append:
                    result = store.run(identity, lambda payload: {"query": payload["query"],
                        "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
                    self.assertEqual(result["answer"], "仍然可以交付的完整解释。")
                    self.assertIsNone(result["classroom_recap"])
                    self.assertEqual(store.brief_status(identity), "rejected")
                    self.assertFalse(store.deliver_brief(identity))
                    self.assertFalse(store._pending_path(identity, "brief_pending").exists())
                    append.assert_not_called()
                self.assertEqual(len(model.requests), 1)

    def test_v2_completed_checkpoint_retains_the_original_delivery_body(self):
        from run.services import classroom_agent as module
        agent, _, _ = self.make_agent(Model([RuntimeError("interrupted")]), "v2-compat")
        with patch.object(module, "requests_session_for_url", self.transport):
            with self.assertRaises(RuntimeError): agent.answer("它", [], [], "结构")
        agent.state["version"] = 2
        agent.state["answer"] = "旧版回答" * 260
        agent._save()
        before = agent.metadata()["classroom_recap"]
        rebuilt, _, _ = self.make_agent(Model([]), "v2-compat")
        self.assertEqual(rebuilt.answer("它", [], [], "结构"), agent.state["answer"])
        self.assertEqual(rebuilt.metadata()["classroom_recap"], before)

    def test_invalid_or_incomplete_final_response_is_not_a_completed_answer(self):
        from run.services import classroom_agent as module
        cases = [("{broken", None, None), (json.dumps({"answer": 123, "recap": None}), None, None),
            (json.dumps(final("不完整回答。")), "length", None), (None, "stop", "refused")]
        for index, (content, finish, refusal) in enumerate(cases):
            with self.subTest(index=index):
                model = Model([])
                def create(**kwargs):
                    model.requests.append(kwargs)
                    return response_fixture(content, status="incomplete" if finish == "length" else "completed", refusal=refusal)
                model.create = create
                agent, store, identity = self.make_agent(model, "invalid-final-" + str(index))
                with patch.object(module, "requests_session_for_url", self.transport), patch.object(module, "append_daily_brief") as append:
                    with self.assertRaises((ValueError, RuntimeError)):
                        store.run(identity, lambda payload: {"query": payload["query"],
                            "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
                    append.assert_not_called()
                self.assertIsNone(store.result(identity))
                self.assertTrue(store._pending_path(identity).exists())
                self.assertEqual(len(model.requests), 1)
                receipts = list(agent.path.parent.glob("model_response_*.json"))
                self.assertEqual(len(receipts), 1)
                saved = json.loads(receipts[0].read_text(encoding="utf-8"))
                self.assertEqual(saved["status"], "incomplete" if finish == "length" else "completed")
                if refusal:
                    self.assertEqual(saved["output"][0]["content"][0]["refusal"], refusal)

    def test_legacy_pending_write_keeps_its_original_identity(self):
        from run.services import classroom_agent as module
        from run.services.knowledge_questions import _hash
        model = Model([RuntimeError("interrupted")])
        agent, _, _ = self.make_agent(model, "legacy-pending")
        with patch.object(module, "requests_session_for_url", self.transport):
            with self.assertRaises(RuntimeError): agent.answer("它", [], [], "结构")
            agent.state["version"] = 1
            write = call("append_daily_brief", {"summary": "旧任务的原始回顾", "source_ids": ["elite:elite2"]}, "legacy-write")
            agent.state["messages"].append({"role": "assistant", "content": None, "tool_calls": [{"id": write.id,
                "type": "function", "function": {"name": write.function.name, "arguments": write.function.arguments}}]})
            agent._save()
            rebuilt, _, identity = self.make_agent(Model(["旧任务完成。"]), "legacy-pending")
            rebuilt.answer("它", [], [], "结构")
            self.assertTrue(rebuilt.metadata()["brief_saved"])
            self.assertIsNone(rebuilt.metadata()["classroom_recap"])
            from database import SessionLocal, ClassroomBriefEntry
            with SessionLocal() as db:
                self.assertEqual(db.query(ClassroomBriefEntry).filter_by(user_id=2, request_id=_hash([identity, "daily_brief"])).count(), 1)

    def test_failed_recall_still_answers_and_can_request_better_query(self):
        from run.services import classroom_agent as module
        model = Model([[call("recall_learning_memory", {"query": "先验 后验", "kinds": ["elite"]}, "refine")], "根据补充检索解释。"])
        agent, _, _ = self.make_agent(model, "refined-query")
        with patch.object(module, "recall_memory", side_effect=[RuntimeError("offline"), {"items": [], "unavailable": []}]) as recall:
            self.assertIn("补充检索", agent.answer("它", [], [], "结构"))
        self.assertEqual(recall.call_count, 2)
        self.assertEqual(agent.state["trace"][0]["status"], "error")
        self.assertEqual(agent.state["calls"], 1)

    def test_deleted_recap_is_terminal_and_cleared_pending_job_cannot_write(self):
        from run.services import classroom_agent as module
        from database import SessionLocal, KnowledgeCardSnapshot
        agent, store, identity = self.make_agent(Model([final("这是回答。", "应保留的概念连接。")]), "deleted-recap", owner=1)
        with patch.object(module, "requests_session_for_url", self.transport):
            store.run(identity, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
            self.assertTrue(store.deliver_brief(identity))
            path, _ = store._read(identity)
            receipt = json.loads((path / "brief_receipt.json").read_text(encoding="utf-8"))
            with SessionLocal() as db:
                db.delete(db.get(KnowledgeCardSnapshot, receipt["card_id"])); db.commit()
            # Simulate SQL success followed by a crash before retaining the local receipt.
            (path / "brief_receipt.json").unlink()
            self.assertFalse(store.deliver_brief(identity))
            self.assertEqual(store.brief_status(identity), "deleted")
            with patch.object(module, "append_daily_brief") as append:
                self.assertFalse(store.deliver_brief(identity))
                append.assert_not_called()
            self.assertFalse(store._pending_path(identity, "brief_pending").exists())
        agent, store, identity = self.make_agent(Model([final("另一个回答。", "另一个概念连接。")]), "clear-pending")
        with patch.object(module, "requests_session_for_url", self.transport):
            store.run(identity, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
        with patch.object(store, "try_clear", return_value=True): store.clear("clear-pending", 2, "root")
        with patch.object(module, "append_daily_brief") as append:
            self.assertFalse(store.try_deliver_brief(identity))
            append.assert_not_called()
        self.assertFalse(store._pending_path(identity, "brief_pending").exists())

    def test_recap_rejects_unproven_sources_before_http_write(self):
        from run.services import classroom_agent as module
        from run.services.knowledge_questions import _hash
        from run.services.elite_ideas_persistence import _atomic_write_json
        agent, store, identity = self.make_agent(Model([final("课堂解释。", "课堂要点。")]), "source-check")
        with patch.object(module, "requests_session_for_url", self.transport):
            result = store.run(identity, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
        result["classroom_recap"]["sources"] = [{"source_id": "elite:foreign", "id": "foreign"}]
        path, job = store._read(identity)
        _atomic_write_json(str(path / "result.json"), {"version": 1, "input_sha256": job["input_sha256"],
            "result_sha256": _hash(result), "result": result})
        with patch.object(module, "append_daily_brief") as append:
            self.assertFalse(store.try_deliver_brief(identity))
            append.assert_not_called()
        self.assertEqual(store.result(identity)["answer"], "课堂解释。")

    def test_status_http_requires_matching_login_and_never_creates_work(self):
        from fastapi import FastAPI
        from fastapi.testclient import TestClient
        from DB.auth import secure_routes, signing_key
        from jose import jwt
        from run.api import knowledge as gateway
        from run.services import classroom_agent as module
        agent, store, identity = self.make_agent(Model(["已归档回答。"]), "status-auth")
        with patch.object(module, "requests_session_for_url", self.transport):
            store.run(identity, lambda payload: {"query": payload["query"],
                "answer": agent.answer(payload["query"], [], [], "结构"), **agent.metadata()})
        app = FastAPI()
        app.include_router(gateway.router)
        secure_routes(app, gateway=True)
        client = TestClient(app)
        headers = {"Authorization": "Bearer " + jwt.encode({"sub": "agent-2", "user_id": 2, "exp": 4102444800}, signing_key(), algorithm="HS256")}
        body = {"sessionId": "status-auth", "treeId": "root", "requestId": "status-auth"}
        with patch.object(gateway, "QUESTION_JOBS", store), patch.object(gateway, "_kt_get_or_create_session", side_effect=AssertionError("No model session")):
            self.assertEqual(client.post("/knowledge_tree/question/status", json=body).status_code, 401)
            self.assertEqual(client.post("/knowledge_tree/question/status", json={**body, "userId": 1}, headers=headers).status_code, 403)
            self.assertEqual(client.post("/knowledge_tree/question/status", json=body, headers=headers).json()["data"]["answer"], "已归档回答。")
            with patch.object(store, "accept", side_effect=AssertionError("Status cannot accept new work")):
                self.assertEqual(client.post("/knowledge_tree/question/status", json={**body, "requestId": "missing"}, headers=headers).status_code, 404)

    def test_default_mode_preserves_old_request_identity_and_callback_is_distinct(self):
        from run.services.knowledge_questions import KnowledgeQuestionStore
        from run.api.gateway_schemas import KnowledgeTreeQARequest
        store = KnowledgeQuestionStore(Path(self.files.name) / "compat")
        req = KnowledgeTreeQARequest(sessionId="legacy", query="旧问题", userId=1, treeId="root", requestId="stable")
        old = req.model_dump(exclude={"answer_mode", "node_content"})
        identity = store.accept(old)
        self.assertEqual(store.accept(req.model_dump()), identity)
        with self.assertRaises(ValueError): store.accept({**req.model_dump(), "answer_mode": "callback"})
        with self.assertRaises(ValueError): KnowledgeTreeQARequest(sessionId="s", query="q", answerMode="unknown")

    def test_jwt_cannot_read_another_account_or_execute_service_write(self):
        from fastapi.testclient import TestClient
        from main import app
        from jose import jwt
        from DB.auth import signing_key
        token = jwt.encode({"sub": "agent-1", "user_id": 1, "exp": 4102444800}, signing_key(), algorithm="HS256")
        raw = TestClient(app)
        headers = {"Authorization": "Bearer " + token}
        own = raw.post("/api/v1/classroom/memory/search", json={"user_id": 1, "query": "贝叶斯", "kinds": ["elite"]}, headers=headers)
        self.assertEqual(own.status_code, 200, own.text)
        self.assertEqual(raw.post("/api/v1/classroom/memory/search", json={"user_id": 2, "query": "贝叶斯"}, headers=headers).status_code, 403)
        self.assertEqual(raw.post("/api/v1/classroom/brief/append", json=self.append_body("f"), headers=headers).status_code, 403)

    def test_gateway_callback_runs_actual_answer_path_and_returns_matching_mode_receipt(self):
        from run.api import knowledge as gateway
        from run.services.knowledge_questions import KnowledgeQuestionStore
        from run.api.gateway_schemas import KnowledgeTreeQARequest
        from fastapi import BackgroundTasks, Response
        sys.path.insert(0, str(ROOT / "knowledge_tree"))
        from learning_qa import LearningQASystem
        from knowledge_tree.chroma_search import ConversationHistory
        import threading
        from run.services import classroom_agent as module
        qa = LearningQASystem.__new__(LearningQASystem)
        qa.request_lock = threading.RLock()
        qa.conversation_history = ConversationHistory()
        qa.learning_search = SimpleNamespace(conversation_history=ConversationHistory())
        qa.qa_search = SimpleNamespace(conversation_history=ConversationHistory())
        qa.learning_search.clear_history = qa.learning_search.conversation_history.clear
        qa.qa_search.clear_history = qa.qa_search.conversation_history.clear
        qa.trajectory_history = []
        qa.llm_client = Model([[call("recall_learning_memory", {"query": "贝叶斯", "kinds": ["elite"]}, "r")],
            final("贝叶斯连接来自 elite:elite2。", "贝叶斯连接先验、似然与后验。", ["elite:elite2"])])
        result = {"documents": [], "metadatas": [], "ids": []}
        qa.retrieve_learning_context = lambda *args, **kwargs: result
        qa.retrieve_qa_context = lambda *args, **kwargs: result
        store = KnowledgeQuestionStore(Path(self.files.name) / "gateway")
        request = KnowledgeTreeQARequest(sessionId="gateway", query="它什么意思？", requestId="gateway",
            userId=2, treeId="root", nodeId="n", nodeTitle="贝叶斯", nodeContent="当前节点内容", answerMode="callback", saveAnalysis=False)
        response = Response()
        with patch.object(gateway, "QUESTION_JOBS", store), patch.object(gateway, "_kt_get_or_create_session", return_value=qa), \
                patch.object(module, "requests_session_for_url", self.transport):
            answer = gateway.knowledge_tree_qa_ask(request, BackgroundTasks(), response)
            self.assertEqual(answer["data"]["answerMode"], "callback")
            self.assertEqual(answer["data"]["acknowledgedRequest"]["answerMode"], "callback")
            self.assertEqual(response.headers["X-Knowledge-Question-Completed"], "1")
            self.assertEqual(answer["data"]["agentTrace"][0]["tool"], "recall_learning_memory")
            self.assertEqual(answer["data"]["briefStatus"], "pending")
            identity = store.accept(request.model_dump())
            self.assertEqual(store.result(identity)["answer"], answer["data"]["answer"])
            self.assertEqual(gateway.knowledge_tree_qa_ask(request, BackgroundTasks(), Response())["data"]["answer"], answer["data"]["answer"])
            import requests
            with patch.object(module, "append_daily_brief", side_effect=requests.Timeout("SQL unavailable")):
                self.assertFalse(store.try_deliver_brief(identity))
            self.assertEqual(gateway.knowledge_tree_qa_ask(request, BackgroundTasks(), Response())["data"]["answer"], answer["data"]["answer"])
            with patch("run.services.knowledge_questions.requests_session_for_url", self.transport):
                gateway._complete_knowledge_question(identity)
            self.assertEqual(gateway.knowledge_tree_qa_ask(request, BackgroundTasks(), Response())["data"]["briefStatus"], "saved")
            from run.api.gateway_schemas import KnowledgeTreeQuestionStatusRequest
            with patch.object(gateway, "_kt_get_or_create_session", side_effect=AssertionError("Status must not create a model session")):
                status = gateway.knowledge_tree_question_status(KnowledgeTreeQuestionStatusRequest(
                    sessionId="gateway", userId=2, treeId="root", requestId="gateway"))["data"]
                self.assertEqual(status["answerStatus"], "saved")
                self.assertEqual(status["briefStatus"], "saved")
                self.assertEqual(status["answer"], answer["data"]["answer"])


if __name__ == "__main__": unittest.main()
