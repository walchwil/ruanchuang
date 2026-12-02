import sys
import unittest
from pathlib import Path
from unittest import skipUnless

KNOWLEDGE_TREE_ROOT = str(Path(__file__).resolve().parents[1] / "knowledge_tree")
if KNOWLEDGE_TREE_ROOT not in sys.path:
    sys.path.insert(0, KNOWLEDGE_TREE_ROOT)


try:
    from knowledge_tree.chroma_search import (  # noqa: E402
        ContextualCompressionSearch,
        ConversationHistory,
        QueryReformulator,
    )
    CHROMA_AVAILABLE = True
except ModuleNotFoundError:
    CHROMA_AVAILABLE = False

from knowledge_tree.structure_context import build_structure_context  # noqa: E402


class _FakeCollection:
    def query(self, **kwargs):
        return {
            "documents": [["ancestor", "current", "unrelated"]],
            "distances": [[0.05, 0.4, 0.01]],
            "metadatas": [[
                {"nodeId": "parent", "path": "数学 > 概率"},
                {"nodeId": "current", "path": "数学 > 概率 > 条件概率"},
                {"nodeId": "other", "path": "物理 > 力学"},
            ]],
            "ids": [["parent", "current", "other"]],
        }


class KnowledgeTreeRetrievalTest(unittest.TestCase):
    @skipUnless(CHROMA_AVAILABLE, "chromadb is an optional RAG dependency")
    def test_structure_rerank_prioritizes_current_node(self):
        search = ContextualCompressionSearch.__new__(ContextualCompressionSearch)
        search.collection = _FakeCollection()
        search.conversation_history = ConversationHistory()
        search.query_reformulator = QueryReformulator()
        result = search.search_with_context(
            "它为什么这样？",
            n_results=3,
            n_after_compression=3,
            use_history=False,
            use_compression=False,
            structural_node_id="current",
            structural_path="数学 > 概率 > 条件概率",
        )
        self.assertEqual(result.ids[0], "current")
        self.assertEqual(result.metadatas[0]["nodeId"], "current")

    def test_structure_context_contains_node_and_trajectory(self):
        context = build_structure_context(
            {
                "tree_id": "tree-1",
                "node_id": "n10",
                "node_title": "条件概率",
                "node_path": ["概率", "条件概率"],
            },
            [{"query": "贝叶斯公式为什么要这样变形？", "node_title": "贝叶斯公式"}],
        )
        self.assertIn("节点ID：n10", context)
        self.assertIn("前序提问轨迹", context)
        self.assertIn("贝叶斯公式为什么要这样变形？", context)

    def test_tenth_question_recalls_earlier_relevant_detour_and_recent_explanation(self):
        trajectory = [{"query": "为什么先验要更新？", "answer": "贝叶斯把先验和证据结合。", "node_title": "贝叶斯"}]
        trajectory += [{"query": f"力学问题{i}", "answer": f"力学解释{i}", "node_title": "物理"} for i in range(8)]
        context = build_structure_context({"node_id": "posterior", "node_title": "贝叶斯后验", "node_path": ["概率", "后验"]},
            trajectory, query="那这里为什么要乘？")
        self.assertIn("为什么先验要更新", context)
        self.assertIn("贝叶斯把先验和证据结合", context)
        self.assertIn("力学解释7", context)


if __name__ == "__main__":
    unittest.main()
