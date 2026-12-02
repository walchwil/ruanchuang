import unittest

from knowledge_tree.retrieval_metrics import recall_at_k, reciprocal_rank, summarize_cases


class RetrievalMetricsTest(unittest.TestCase):
    def test_recall_counts_all_relevant_items_and_zero_k_is_empty(self):
        self.assertEqual(recall_at_k(["a", "a"], ["a", "b"], 2), 0.5)
        self.assertEqual(recall_at_k(["a"], ["a"], 0), 0.0)
    def test_recall_and_rank(self):
        self.assertEqual(recall_at_k(["a", "target"], ["target"], 2), 1.0)
        self.assertEqual(reciprocal_rank(["a", "target"], ["target"]), 0.5)

    def test_summary_includes_latency(self):
        result = summarize_cases(
            [
                {"retrieved_ids": ["n1"], "relevant_ids": ["n1"], "latency_ms": 8},
                {"retrieved_ids": ["n3"], "relevant_ids": ["n2"], "latency_ms": 12},
            ],
            k=1,
        )
        self.assertEqual(result["recall_at_k"], 0.5)
        self.assertEqual(result["mrr"], 0.5)
        self.assertEqual(result["p95_latency_ms"], 12.0)


if __name__ == "__main__":
    unittest.main()
