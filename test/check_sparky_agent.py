"""Graph/control tests use scripted inference, not a claimed test of a real model's creativity."""
from functools import partial
import json
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from run.services.sparky_agent import SparkyAgent, Budgets, Assessment, SparkyModelError, render_associations, pleasant_length
from run.services.sparky_search import HybridSearch, digest


def source(identity="daily-brief:1", day="2026-08-09", text="LSTM用输入门、遗忘门和输出门选择性调节信息与记忆。", kind="brief"):
    return {"source_id": identity, "kind": kind, "target_date": day, "title": "LSTM门控思想" if "LSTM" in text else "课堂知识",
        "text": text, "revision": digest(text), "payload": {"key_concepts": text, "source_handouts": ["深度学习"]}}


def candidate(identity="good", classroom="daily-brief:1", body=None):
    return {"candidate_id": identity, "screenshot_ids": ["screenshot:1"], "classroom_source_ids": [classroom],
        "shared_idea": "可学习的门控让模型选择性调节信息", "mapping": "LSTM调节记忆写入和读取，注意力门调节特征通过。",
        "learning_value": "从具体网络提升到信息流可被学习控制的设计视角", "boundary": "门控对象不同，不是同一个网络。",
        "posterior_insight": "你在LSTM初次遇到的门控，是一种可迁移的信息流控制思想，也能帮助理解Gated Attention。",
        "key_concepts": body or "## 课外信息要点\nGated Attention用门控调节注意力信息。\n\n## 课内简报要点\nLSTM用门控制信息与记忆。\n\n## 关联点列表\n共同思想是让模型学习何时允许哪些信息通过。先理解这个问题，再看具体门控结构，比背网络名字更有用。\n\n## 建议的复习/练习路径\n看一看这两个模型的门分别控制什么。"}


def judgment(identity="good", score=95, enough=True, read_ids=()):
    return {"candidate_id": identity, "naturalness": score, "transfer_value": score,
        "reasonableness": score, "information_sufficient": enough, "reason": "具体思想对应" if enough else "截图解释不清",
        "missing_information": "门调节什么信息" if not enough else "", "search_queries": ["门控 信息流 LSTM"],
        "read_source_ids": list(read_ids)}


def stop_plan(): return {"action": "stop", "queries": [], "source_ids": [], "focus": "", "reason": "没有新方向"}


class Provider:
    def __init__(self, root, rows=()):
        self.owner, self.root, self.unavailable = 1, Path(root), []
        self.rows, self.all_calls, self.read_calls = list(rows), 0, 0

    def all(self):
        self.all_calls += 1
        return self.rows

    def read_details(self, row, focus):
        self.read_calls += 1
        return {**row, "text": row["text"] + "\n补充：门调节当前输入特征。", "details_loaded": True}


class SparkyGraphCheck(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sparky-graph-", dir=ROOT / "data/test")
        self.addCleanup(self.temp.cleanup)
        self.folder = Path(self.temp.name)
        self.images = [{"extracted": {"summary": "Gated Attention", "ocr_text": "注意力中的门选择性调节信息。"}}]

    def run_graph(self, callback, sources=None, provider=None, budgets=None):
        rows = [source()] if sources is None else sources
        provider = provider or Provider(self.folder, rows)
        agent = SparkyAgent(provider, self.folder / "graph", model_call=callback, budgets=budgets or Budgets(),
            search_factory=partial(HybridSearch, semantic=False))
        return agent.run(date_a="2026-09-07", date_b="2026-08-09", screenshots=self.images, sources=rows)

    def test_lstm_gated_attention_success_is_two_calls_no_history_or_encoder_cold_start(self):
        calls = []
        provider = Provider(self.folder)
        def model(stage, prompt, payload):
            calls.append(stage)
            self.assertNotIn("修改表达动作", prompt)
            if stage == "worker":
                self.assertEqual(payload["primary_material"], "每日简报")
                self.assertEqual(payload["auxiliary_material"], "Elite Ideas")
                return {"associations": [candidate()]}
            return {"assessments": [judgment()]}
        with patch("run.services.sparky_search.semantic_encoder", side_effect=AssertionError("No model cold load")):
            result = self.run_graph(model, sources=[source(), source("elite:1", kind="elite", text="门控让信息选择性通过")], provider=provider)
        self.assertEqual(calls, ["worker", "critic"])
        self.assertEqual(provider.all_calls, 0)
        self.assertEqual(result["tool_calls"], 0)
        self.assertEqual(result["discovery_status"], "found")
        self.assertIn("信息流", result["associations"][0]["learning_value"])
        self.assertLessEqual(len(result["posterior_insight"]), 160)
        self.assertLessEqual(len(result["key_concepts"]), 950)
        self.assertNotIn("95", result["key_concepts"])

    def test_weighted_percent_strict_threshold_and_insufficient_information(self):
        self.assertFalse(Assessment(**judgment(score=90)).passed)
        self.assertTrue(Assessment(**judgment(score=90.01)).passed)
        self.assertFalse(Assessment(**judgment(score=100, enough=False)).passed)
        weighted = Assessment(**{**judgment(), "naturalness": 100, "transfer_value": 80, "reasonableness": 95})
        self.assertEqual(weighted.total, 91)
        self.assertTrue(weighted.passed)
        def model(stage, prompt, payload):
            return {"associations": [candidate()]} if stage == "worker" else {"assessments": [judgment(score=90)]} if stage == "critic" else stop_plan()
        result = self.run_graph(model)
        self.assertEqual(result["discovery_status"], "not_found_in_scope")
        self.assertNotIn("LSTM用门", result["key_concepts"])

    def test_cross_date_search_returns_real_source_dates_and_fixed_screenshot_date(self):
        original = source(day="2026-08-09", text="双缝干涉中的光程差与条纹位置")
        history = source("daily-brief:2", day="2026-08-01")
        provider = Provider(self.folder, [original, history, source("elite:2", "2026-08-01", "门控让信息选择性通过", "elite")])
        rounds = 0
        def model(stage, prompt, payload):
            nonlocal rounds
            if stage == "worker":
                rounds += 1
                self.assertEqual(payload["date_a"], "2026-09-07")
                ids = {row["source_id"] for row in payload["classroom_sources"]}
                if rounds == 2: self.assertIn("daily-brief:2", ids)
                return {"associations": [candidate(classroom="daily-brief:1" if rounds == 1 else "daily-brief:2")]}
            if stage == "critic": return {"assessments": [judgment(score=65 if rounds == 1 else 96)]}
            return {"action": "search", "queries": ["LSTM 门控 信息"], "source_ids": [], "focus": "信息选择性调节", "reason": "查找门控课堂材料"}
        result = self.run_graph(model, [original], provider)
        self.assertEqual(result["requested_dates"], {"external": "2026-09-07", "classroom": "2026-08-09"})
        self.assertEqual(result["actual_dates"], ["2026-08-01"])
        self.assertIn("2026-08-01", result["key_concepts"])
        self.assertEqual(result["tool_calls"], 1)

    def test_repeated_read_stops_without_rewriting_branch(self):
        provider = Provider(self.folder, [source()])
        def model(stage, prompt, payload):
            if stage == "worker": return {"associations": [candidate()]}
            if stage == "critic": return {"assessments": [judgment(enough=False, read_ids=["daily-brief:1"])]}
            return {"action": "read", "queries": [], "source_ids": ["daily-brief:1"], "focus": "门调节什么", "reason": "补充解释"}
        result = self.run_graph(model, provider=provider)
        self.assertEqual(provider.read_calls, 1)
        self.assertEqual(result["stop_reason"], "no_new_material")
        self.assertLessEqual(result["model_calls"], 8)

    def test_round_budget_and_empty_library_do_not_spin(self):
        def model(stage, prompt, payload):
            if stage == "worker": return {"associations": [candidate()]}
            if stage == "critic": return {"assessments": [judgment(score=70)]}
            self.fail("Planner exceeds round budget")
        result = self.run_graph(model, budgets=Budgets(rounds=1))
        self.assertEqual(result["stop_reason"], "budget_exhausted")
        self.assertEqual(result["discovery_status"], "undetermined")
        empty_dir = self.folder / "empty"
        agent = SparkyAgent(Provider(self.folder), empty_dir, model_call=lambda *args: self.fail("Empty-library inference"))
        empty = agent.run(date_a="2026-09-07", date_b="2026-08-09", screenshots=self.images, sources=[])
        self.assertEqual(empty["model_calls"], 0)
        self.assertEqual(empty["stop_reason"], "empty_library")

    def test_unknown_sources_and_incomplete_critic_are_not_published(self):
        def model(stage, prompt, payload): return {"associations": [candidate(classroom="foreign:secret")]}
        with self.assertRaises(SparkyModelError): self.run_graph(model)
        other = SparkyAgent(Provider(self.folder), self.folder / "bad-critic", model_call=lambda stage, *args:
            {"associations": [candidate()]} if stage == "worker" else {"assessments": []})
        with self.assertRaises(SparkyModelError):
            other.run(date_a="2026-09-07", date_b="2026-08-09", screenshots=self.images, sources=[source()])

    def test_checkpoint_recovers_failed_critic_without_rerunning_worker(self):
        calls = []
        broken = True
        def model(stage, prompt, payload):
            calls.append(stage)
            if stage == "worker": return {"associations": [candidate()]}
            if broken: raise OSError("temporary provider failure")
            return {"assessments": [judgment()]}
        with self.assertRaises(OSError): self.run_graph(model)
        broken = False
        result = self.run_graph(model)
        self.assertEqual(calls, ["worker", "critic", "critic"])
        self.assertEqual(result["discovery_status"], "found")
        self.assertEqual(self.run_graph(lambda *args: self.fail("Finished graph repeated inference")), result)

    def test_failed_checkpoint_cannot_be_relabelled_as_a_new_pipeline(self):
        def model(stage, *args):
            if stage == "worker": return {"associations": [candidate()]}
            raise OSError("temporary failure")
        with self.assertRaises(OSError): self.run_graph(model)
        with patch("run.services.sparky_agent.pipeline_revision", return_value="changed-policy"):
            with self.assertRaises(SparkyModelError): self.run_graph(lambda *args: self.fail("Old checkpoint was inferred again"))

    def test_provider_failure_remains_undetermined_not_absence(self):
        provider = Provider(self.folder)
        provider.all = lambda: (_ for _ in ()).throw(OSError("offline"))
        def model(stage, prompt, payload):
            if stage == "worker": return {"associations": [candidate()]}
            if stage == "critic": return {"assessments": [judgment(score=50)]}
            return {"action": "search", "queries": ["LSTM"], "source_ids": [], "focus": "门控", "reason": "查历史"}
        result = self.run_graph(model, provider=provider)
        self.assertEqual(result["discovery_status"], "undetermined")
        self.assertIn("尚未完成", result["posterior_insight"])

    def test_display_is_short_heading_compatible_and_does_not_include_rejected_text(self):
        import re
        rows = [candidate(body="## 关联点列表\n" + "让信息流控制成为可学习的策略。" * 100)]
        insight, body = render_associations(rows, {"daily-brief:1": source()}, "2026-08-09")
        self.assertLessEqual(len(insight), 160)
        self.assertLessEqual(len(body), 950)
        # Same heading grammar used by the unchanged Android parseConceptSections.
        self.assertTrue(re.findall(r"##\s*(.+?)\n(.*?)(?=\n##\s*.+?$|\Z)", body, re.S))
        self.assertIn("关联点列表", body)

    def test_display_preserves_complete_sentence_when_later_sentence_overflows(self):
        self.assertEqual(pleasant_length("门控调节信息。" + "后续很长的解释" * 30, 100), "门控调节信息。")

    def test_partial_acceptance_never_displays_rejected_candidate(self):
        good, weak = candidate(), candidate("weak")
        weak["posterior_insight"] = weak["key_concepts"] = "牵强内容不得出现"
        def model(stage, prompt, payload):
            if stage == "worker": return {"associations": [good, weak]}
            if stage == "critic": return {"assessments": [judgment(), judgment("weak", score=30)]}
            self.fail("One accepted candidate should finish")
        result = self.run_graph(model)
        self.assertEqual(len(result["associations"]), 1)
        self.assertNotIn("牵强内容", result["posterior_insight"] + result["key_concepts"])

    def test_empty_query_can_reformulate_and_last_tool_still_allows_judgment(self):
        original = source(text="双缝干涉实验光程差")
        history = source("daily-brief:2", "2026-08-01")
        provider = Provider(self.folder, [original, history])
        rounds, plans = 0, 0
        def model(stage, prompt, payload):
            nonlocal rounds, plans
            if stage == "worker":
                rounds += 1
                return {"associations": [candidate(classroom="daily-brief:1" if rounds == 1 else "daily-brief:2")]}
            if stage == "critic": return {"assessments": [judgment(score=40 if rounds == 1 else 96)]}
            plans += 1
            if plans == 2: self.assertEqual(payload["last_search_result"]["result_count"], 0)
            return {"action": "search", "queries": ["zzzznomatch" if plans == 1 else "LSTM 门控"],
                "source_ids": [], "focus": "门控", "reason": "改写查询"}
        result = self.run_graph(model, [original], provider, Budgets(tools=2))
        self.assertEqual(rounds, 2)
        self.assertEqual(result["tool_calls"], 2)
        self.assertEqual(result["discovery_status"], "found")

    def test_repeated_search_query_stops_before_another_search(self):
        provider = Provider(self.folder, [source()])
        def model(stage, prompt, payload):
            if stage == "worker": return {"associations": [candidate()]}
            if stage == "critic": return {"assessments": [judgment(score=30)]}
            return {"action": "search", "queries": ["zzzznomatch"], "source_ids": [],
                "focus": "缺口", "reason": "搜索"}
        result = self.run_graph(model, provider=provider)
        self.assertEqual(result["stop_reason"], "repeated_query")
        self.assertEqual(provider.all_calls, 1)


if __name__ == "__main__": unittest.main()
