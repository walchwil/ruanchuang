"""Real archives, SQLite catalogue, offline Chroma and LangGraph; no paid model or business writes."""
import json
import os
from pathlib import Path
import sys
import tempfile
import threading
import unittest
from types import SimpleNamespace
from unittest.mock import patch
from responses_fixture import response_fixture

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "knowledge_tree")]

from knowledge_tree.learning_memory import (learning_packet, turn_ref, validate_episode, bounded_excerpt,
    strict_json_schema, LearningEpisode)
from knowledge_tree.structure_context import tree_neighborhood
from run.services.knowledge_questions import KnowledgeQuestionStore, _hash
from run.services.learning_episode_store import retrieve_episodes


TREE = {"id": "root", "title": "光学", "content": "光学课程", "children": [
    {"id": "interference", "title": "双缝干涉", "content": "强度取决于两路光的相位差。", "relatedNodeId": "coherence", "children": []},
    {"id": "coherence", "title": "相干条件", "content": "频率相同不是充分条件。相位差必须保持稳定。", "children": []}]}


def episode(ref, summary="可能混淆同频与相干，尚待确认。", supersedes=()):
    return {"summary": summary, "focus": "同频是否充分", "claims": [{"concept": "相干条件",
        "claim": summary, "kind": "model_inference", "status": "unresolved",
        "evidence_refs": [ref], "supersedes": list(supersedes)}],
        "explanation_attempts": ["解释过相位差稳定性，不能据此推断掌握"], "unresolved_items": ["需要学生后续反馈"]}


class Model:
    def __init__(self):
        self.requests = []
        self.responses = self

    def create(self, **kwargs):
        self.requests.append(json.loads(json.dumps(kwargs)))
        if kwargs.get("text", {}).get("format", {}).get("name") == "learning_episode":
            inputs = json.loads(kwargs["input"][-1]["content"])
            ref = inputs["evidence"][-1]["turn_ref"]
            reply = episode(ref)
        else:
            reply = {"answer": "同频仍需要相位差保持稳定；这是前面稳定条纹的条件。", "recap": None,
                "teaching_action": "diagnose_and_explain"}
        return response_fixture(reply)


class LearningMemoryCheck(unittest.TestCase):
    def setUp(self):
        self.files = tempfile.TemporaryDirectory(prefix="learning-memory-", dir=ROOT / "data/test")
        self.addCleanup(self.files.cleanup)
        self.store = KnowledgeQuestionStore(Path(self.files.name) / "questions")
        self.environ = patch.dict(os.environ, {"LEARNING_DB_DISABLE": "1", "KNOWLEDGE_TREE_EMBEDDING_MODE": "hash",
            "HF_HUB_OFFLINE": "1"})
        self.environ.start()
        self.addCleanup(self.environ.stop)

    def request(self, name, node="interference", **extra):
        return {"session_id": "classroom", "user_id": 1, "tree_id": "root", "map_id": 1,
            "node_id": node, "node_title": "伪造客户端标题", "node_content": "伪造客户端内容",
            "query": "为什么", "client_request_id": name, "answer_mode": "callback",
            "save_analysis": True, "defer_analysis": True, **extra}

    def saved(self, name, node="interference", **extra):
        req = self.request(name, node, **extra)
        identity = self.store.accept(req)
        ref = _hash(identity)
        inputs = {"evidence": [{"turn_ref": ref, "job_identity": identity, "query": req["query"], "answer": "解释"}],
            "tree_revision": _hash(TREE), "previous_claim_refs": []}
        self.store.run(identity, lambda body: {"query": body["query"], "answer": "解释", "analysis_inputs": inputs})
        return identity, ref

    def analyze(self, identity, data):
        self.store.analyze(identity, lambda _: data, lambda **kw: kw["doc_id"])

    def retrieve(self, before, **extra):
        return retrieve_episodes(self.store, self.request("reader"), before=before, query="相干条件",
            node_id="coherence", tree_revision=_hash(TREE), related_ids=["interference"], **extra)

    def test_topology_resolves_real_ancestors_related_and_reverse_edges(self):
        row = tree_neighborhood(TREE, "coherence")
        self.assertEqual(row["current"]["content"], TREE["children"][1]["content"])
        self.assertEqual([r["id"] for r in row["ancestors"]], ["root"])
        self.assertEqual([r["id"] for r in row["related"]], ["interference"])
        self.assertIn("未经先修", row["relation_semantics"])
        with self.assertRaises(ValueError): tree_neighborhood(TREE, "absent")

    def test_formula_and_conditions_remain_in_one_block(self):
        formula = "I=I1+I2+2sqrt(I1 I2)cos(delta)\n适用条件：相位差在观测期间稳定。"
        text, omitted = bounded_excerpt("无关段落" * 40 + "\n\n" + formula, "相位差", 130)
        self.assertTrue(omitted)
        self.assertIn(formula, text)

    def test_short_question_keeps_old_parent_and_correction(self):
        rows = [{"turn_ref": f"r{i}", "archive_client_request_id": f"client{i}", "node_id": "other",
            "query": f"无关问题{i}", "answer": "无关答复", "created_at": f"2026-10-01T00:00:{i:02d}Z"} for i in range(14)]
        rows[0]["query"] = "不是这个，我问的是相位。"
        packet = learning_packet(rows, [], query="那为什么", node_id="coherence", parent_turn_id="client1")
        self.assertTrue(packet["parent_available"])
        self.assertIn("r1", [r["turn_ref"] for r in packet["raw_turns"]])
        self.assertIn("r0", [r["turn_ref"] for r in packet["raw_turns"]])

    def test_explicit_parent_resolves_beyond_recent_window_and_checks_scope_time_deletion(self):
        first, ref = self.saved("old-parent")
        for index in range(55): self.saved(f"detour-{index}", query=f"无关问题{index}")
        rows, _ = self.store.local_questions("classroom", 1, "root", 1, limit=50)
        self.assertNotIn(ref, [row["turn_ref"] for row in rows])
        parent = self.store.parent_question(self.request("reader"), "old-parent", before="2099-01-01T00:00:00Z")
        self.assertEqual(parent["turn_ref"], ref)
        self.assertTrue(learning_packet([parent, *rows], [], query="那为什么", node_id="coherence",
            parent_turn_id="old-parent")["parent_available"])
        self.assertIsNone(self.store.parent_question(self.request("reader", user_id=2), "old-parent", before="2099-01-01T00:00:00Z"))
        path, job = self.store._read(first)
        self.assertIsNone(self.store.parent_question(self.request("reader"), "old-parent", before=job["accepted_at"]))
        from run.services.elite_ideas_persistence import _atomic_write_json
        _atomic_write_json(str(path / "deleted.json"), {"version": 1, "identity": first, "input_sha256": job["input_sha256"]})
        self.assertIsNone(self.store.parent_question(self.request("reader"), "old-parent", before="2099-01-01T00:00:00Z"))

    def test_context_budget_preserves_parent_answer_and_student_correction(self):
        answer = "解释很长" * 1500 + "\n\n公式：I=I1+I2+2sqrt(I1 I2)cos(delta)\n适用条件：相位差稳定。"
        rows = [{"turn_ref": "parent", "archive_client_request_id": "parent-client", "query": "这里为什么", "answer": answer},
            {"turn_ref": "correction", "query": "不是那个意思，我是说相位差", "answer": answer},
            {"turn_ref": "latest", "query": "其他问题", "answer": "其他解释"}]
        packet = learning_packet(rows, [], query="那为什么", node_id="coherence", parent_turn_id="parent-client", max_chars=1000)
        self.assertTrue(packet["budget_exceeded"])
        retained = {row["turn_ref"]: row for row in packet["raw_turns"]}
        self.assertEqual(retained["parent"]["answer"], answer)
        self.assertEqual(retained["correction"]["answer"], answer)

    def test_analysis_coverage_does_not_hide_unprocessed_question(self):
        rows = [{"turn_ref": "a", "query": "同频够吗"}, {"turn_ref": "b", "query": "那为什么"}]
        packet = learning_packet(rows, [{"covered_turn_refs": ["a"]}], query="为什么", node_id="coherence")
        self.assertEqual(packet["unprocessed_turn_refs"], ["b"])
        self.assertEqual([r["query"] for r in packet["raw_turns"]], ["同频够吗", "那为什么"])

    def test_unknown_evidence_and_unavailable_correction_rejected(self):
        with self.assertRaises(ValueError): validate_episode(episode("fake"), [{"turn_ref": "real", "query": "问题"}])
        with self.assertRaises(ValueError): validate_episode(episode("real", supersedes=["fake"]), [{"turn_ref": "real", "query": "问题"}])

    def test_catalogue_recalls_across_nodes_and_excludes_future_version_and_owner(self):
        identity, ref = self.saved("first")
        self.analyze(identity, episode(ref))
        _, job = self.store._read(identity)
        self.assertEqual(self.retrieve(job["accepted_at"]), [])
        future = "2099-01-01T00:00:00Z"
        self.assertEqual(self.retrieve(future)[0]["covered_turn_refs"], [ref])
        self.assertEqual(retrieve_episodes(self.store, self.request("reader", user_id=2), before=future,
            query="相干", node_id="coherence", tree_revision=_hash(TREE)), [])
        self.assertEqual(retrieve_episodes(self.store, self.request("reader"), before=future,
            query="相干", node_id="coherence", tree_revision="edited"), [])

    def test_old_task_finishing_late_cannot_supersede_newer_correction(self):
        first, ref1 = self.saved("first")
        self.analyze(first, episode(ref1))
        old_claim = f"claim:{ref1}:0"
        second, ref2 = self.saved("second", node="coherence", query="你理解错了，我不是不知道同频的条件")
        path, job = self.store._read(second)
        result = self.store.result(second)
        result["analysis_inputs"]["previous_claim_refs"] = [old_claim]
        from run.services.elite_ideas_persistence import _atomic_write_json
        _atomic_write_json(str(path / "result.json"), {"version": 1, "input_sha256": job["input_sha256"],
            "result_sha256": _hash(result), "result": result})
        self.analyze(second, episode(ref2, "旧诊断已被学生纠正", [old_claim]))
        rows = self.retrieve("2099-01-01T00:00:00Z")
        self.assertEqual(next(r for r in rows if r["episode_ref"] == ref1)["claims"], [])
        self.assertEqual(next(r for r in rows if r["episode_ref"] == ref2)["claims"][0]["supersedes"], [old_claim])

    def test_source_deletion_invalidates_episode_even_if_index_survives(self):
        identity, ref = self.saved("delete")
        self.analyze(identity, episode(ref))
        path, job = self.store._read(identity)
        from run.services.elite_ideas_persistence import _atomic_write_json
        _atomic_write_json(str(path / "deleted.json"), {"version": 1, "identity": identity, "input_sha256": job["input_sha256"]})
        self.assertEqual(self.retrieve("2099-01-01T00:00:00Z"), [])

    def test_analysis_retry_reuses_model_result_and_rebuilds_catalogue(self):
        identity, ref = self.saved("retry")
        def fail(**kwargs): raise RuntimeError("vector unavailable")
        with self.assertRaises(RuntimeError): self.store.analyze(identity, lambda _: episode(ref), fail)
        self.store.analyze(identity, lambda _: self.fail("Must not call model again"), lambda **kw: kw["doc_id"])
        self.assertEqual(self.retrieve("2099-01-01T00:00:00Z")[0]["episode_ref"], ref)

    def test_model_failure_backs_off_but_original_question_remains_available(self):
        identity, _ = self.saved("backoff")
        with self.assertRaises(RuntimeError):
            self.store.analyze(identity, lambda _: (_ for _ in ()).throw(RuntimeError("provider unavailable")), lambda **kw: kw["doc_id"])
        with self.assertRaises(RuntimeError):
            self.store.analyze(identity, lambda _: self.fail("Repeated paid inference during backoff"), lambda **kw: kw["doc_id"])
        self.assertEqual(self.store.result(identity)["answer"], "解释")
        self.assertEqual(self.store.analysis_status(identity), "pending")

    def test_running_background_analysis_does_not_block_next_answer(self):
        first, ref = self.saved("running-analysis")
        started, release, answered = threading.Event(), threading.Event(), threading.Event()
        errors = []
        def generate(_):
            started.set()
            if not release.wait(10): raise RuntimeError("Test analysis was not released")
            return episode(ref)
        def analyze():
            try: self.store.analyze(first, generate, lambda **kw: kw["doc_id"])
            except Exception as error: errors.append(error)
        def answer():
            try:
                second = self.store.accept(self.request("while-analyzing"))
                self.store.run(second, lambda body: {"query": body["query"], "answer": "仍可承接原话"})
                answered.set()
            except Exception as error: errors.append(error)
        background = threading.Thread(target=analyze, daemon=True)
        foreground = threading.Thread(target=answer, daemon=True)
        background.start()
        try:
            self.assertTrue(started.wait(5))
            foreground.start()
            self.assertTrue(answered.wait(5), "Foreground waited for optional background generation")
        finally:
            release.set()
            background.join(5)
            if foreground.ident is not None: foreground.join(5)
        self.assertFalse(background.is_alive())
        self.assertFalse(foreground.is_alive())
        self.assertEqual(errors, [])

    def test_completed_analysis_status_requires_valid_receipt(self):
        identity, ref = self.saved("status")
        self.analyze(identity, episode(ref))
        self.assertEqual(self.store.analysis_status(identity), "completed")
        path, _ = self.store._read(identity)
        (path / "analysis_receipt.json").write_text("{}", encoding="utf-8")
        with self.assertRaises(ValueError): self.store.analysis_status(identity)

    def test_compression_does_not_claim_coverage_from_an_omitted_episode(self):
        packet = learning_packet([{"turn_ref": "a", "query": "为什么"}],
            [{"covered_turn_refs": ["a"], "summary": "长摘要" * 1000}], query="为什么", node_id="n", max_chars=1000)
        self.assertEqual(packet["episodes"], [])
        self.assertEqual(packet["unprocessed_turn_refs"], ["a"])

    def test_scene_is_owned_and_frozen_including_profile(self):
        from run.services.classroom_context import prepare_scene
        identity = self.store.accept(self.request("scene"))
        path, job = self.store._read(identity)
        context = {k: job["request"].get(k) for k in ("user_id", "map_id", "tree_id", "node_id", "node_content", "node_title")}
        profile = SimpleNamespace(model_dump=lambda **_: {"style_guidance": "先直觉后公式", "profile_revision": 7})
        with patch("run.services.classroom_context.require_owned_record", return_value={"map_json": TREE}) as owned, \
                patch("run.services.classroom_context.prepare_personalization", return_value=profile) as preferences:
            scene = prepare_scene(path, job, context)
            self.assertEqual(scene["node_title"], "双缝干涉")
            self.assertEqual(scene["tree_revision"], _hash(TREE))
            self.assertEqual(prepare_scene(path, job, {**context, "node_content": "changed"}), scene)
            self.assertEqual(owned.call_count, 1)
            self.assertEqual(preferences.call_count, 1)

    def test_gateway_real_graph_and_background_feed_next_short_question(self):
        from run.api import knowledge as gateway
        from knowledge_tree.learning_qa import LearningQASystem
        from run.api.gateway_schemas import KnowledgeTreeQARequest
        from fastapi import BackgroundTasks, Response
        model = Model()
        def clients(qa): qa.llm_client = qa.callback_client = model
        with patch.object(LearningQASystem, "_init_llm_client", clients):
            qa = LearningQASystem(chroma_path=str(Path(self.files.name) / "chroma"), owned=True)
        # Real scoped material index, with exactly the map revision resolved above.
        qa.qa_search.add_documents(["频率相同不是充分条件。相位差须稳定。"], [{"userId": 1, "mapId": 1,
            "rootId": "root", "nodeId": "coherence", "indexRevision": _hash(TREE)}], ["coherence"])
        profile = SimpleNamespace(model_dump=lambda **_: {"style_guidance": "简短但保留条件", "profile_revision": 3})
        with patch.object(gateway, "QUESTION_JOBS", self.store), patch.object(gateway, "_kt_get_or_create_session", return_value=qa), \
                patch("run.services.classroom_context.require_owned_record", return_value={"map_json": TREE}), \
                patch("run.services.classroom_context.prepare_personalization", return_value=profile), \
                patch("run.services.classroom_agent.recall_memory", return_value={"items": [], "unavailable": []}):
            first = KnowledgeTreeQARequest(sessionId="classroom", userId=1, mapId=1, treeId="root", nodeId="interference",
                requestId="first", query="为什么会有稳定条纹", answerMode="callback")
            response = gateway.knowledge_tree_qa_ask(first, BackgroundTasks(), Response())["data"]
            self.assertEqual(response["runtime"], "langgraph")
            self.assertEqual(len(model.requests), 1)  # Background analysis is not on the foreground path.
            second = first.model_copy(update={"client_request_id": "second", "node_id": "coherence", "query": "那同频还不够吗",
                "parent_turn_id": "first"})
            pending = gateway.knowledge_tree_qa_ask(second, BackgroundTasks(), Response())["data"]
            self.assertEqual(pending["learningMemory"]["unprocessed_turn_refs"], [response["receiptId"]])
            self.assertTrue(model.requests[-1]["instructions"])
            second_inputs = json.loads(model.requests[-1]["input"][0]["content"])["structure"]
            self.assertIn(_hash(TREE), second_inputs)
            original_turns, _ = self.store.local_questions("classroom", 1, "root", 1)
            self.assertEqual(original_turns[0]["node_title"], "双缝干涉")
            self.assertEqual(original_turns[0]["tree_revision"], _hash(TREE))
            first_id = self.store.accept(first.model_dump())
            gateway._complete_knowledge_question_analysis(first_id)
            self.assertEqual(model.requests[-1]["text"]["format"]["name"], "learning_episode")
            analyzed_input = json.loads(model.requests[-1]["input"][-1]["content"])
            self.assertEqual(analyzed_input["scene"]["node_title"], "双缝干涉")
            self.assertEqual(len(analyzed_input["evidence"]), 1)  # Later question cannot leak backwards.
            third = second.model_copy(update={"client_request_id": "third", "query": "为什么", "parent_turn_id": "second"})
            result = gateway.knowledge_tree_qa_ask(third, BackgroundTasks(), Response())["data"]
            self.assertIn(response["receiptId"], result["learningMemory"]["episode_refs"])
            self.assertIn(pending["receiptId"], result["learningMemory"]["unprocessed_turn_refs"])
            self.assertIn("简短但保留条件", model.requests[-1]["input"][0]["content"])
            self.assertEqual(result["teachingAction"], "diagnose_and_explain")
            path, _ = self.store._read(self.store.accept(third.model_dump()))
            self.assertTrue((path / "classroom_graph.sqlite").exists())
            journal = json.loads((path / "agent.json").read_text(encoding="utf-8"))
            self.assertEqual(journal["sources"]["current_node"]["title"], "相干条件")
            # Explicit eager mode generates one episode, and committing/retrying reuses it.
            eager = third.model_copy(update={"client_request_id": "eager", "defer_analysis": False})
            before_calls = len(model.requests)
            gateway.knowledge_tree_qa_ask(eager, BackgroundTasks(), Response())
            eager_id = self.store.accept(eager.model_dump())
            gateway._complete_knowledge_question_analysis(eager_id)
            self.assertEqual(len(model.requests) - before_calls, 2)
            self.assertEqual(self.store.analysis_status(eager_id), "completed")
            # The authoritative raw dialogue remains usable if its derived catalogue is unavailable.
            import sqlite3
            degraded = third.model_copy(update={"client_request_id": "catalogue-unavailable"})
            with patch("run.services.learning_episode_store.retrieve_episodes", side_effect=sqlite3.DatabaseError("fixture failure")):
                output = gateway.knowledge_tree_qa_ask(degraded, BackgroundTasks(), Response())["data"]
            self.assertFalse(output["learningMemory"]["analysis_catalogue_available"])
            self.assertTrue(output["learningMemory"]["unprocessed_turn_refs"])
        from chromadb.api.client import SharedSystemClient
        for system in list(SharedSystemClient._identifier_to_system.values()): system.stop()
        SharedSystemClient.clear_system_cache()

    def test_strict_response_schema_has_required_fields_at_every_object(self):
        schema = strict_json_schema(LearningEpisode)
        for row in [schema, *schema.get("$defs", {}).values()]:
            if "properties" in row:
                self.assertEqual(set(row["properties"]), set(row["required"]))
                self.assertFalse(row["additionalProperties"])


if __name__ == "__main__": unittest.main()
