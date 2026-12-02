"""Retrieval invariants, full-text coverage, vector revision cache, and optional-component failure."""
from functools import partial
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

import numpy as np

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "test")]
from check_sparky_agent import source
from run.services.sparky_search import HybridSearch, LearningSources


class TinyEncoder:
    """Controlled semantic fixture, not evidence about a pretrained model's quality."""
    cache_key = "sparky-semantic-test-v1"
    def __init__(self): self.calls = []
    def encode(self, texts, **kwargs):
        self.calls.append(texts)
        return np.array([[1., 0.] if any(word in text for word in ("门控", "选择性", "信息流")) else [0., 1.] for text in texts], dtype=np.float32)


class SearchCheck(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory(prefix="sparky-search-", dir=ROOT / "data/test")
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)

    def test_tail_content_is_searchable_and_returns_context_not_the_head(self):
        rows = [source(text="这是与门控无关的课堂历史。" * 300 + "\nLSTM用遗忘门和输入门选择性调节信息流。"),
            source("daily-brief:2", text="双缝干涉的光程差")]
        search = HybridSearch(rows, 1, self.root, semantic=False)
        result = search.search(["遗忘门 输入门"], limit=1)
        self.assertEqual(result["items"][0]["source_id"], "daily-brief:1")
        self.assertIn("输入门", result["items"][0]["text"])
        self.assertGreater(result["items"][0]["window"][0], 0)
        self.assertTrue(result["items"][0]["excerpted"])

    def test_semantic_rrf_rerank_and_content_cache_are_real_branches(self):
        encoder = TinyEncoder()
        rows = [source(), source("daily-brief:2", text="双缝干涉与光程差")]
        first = HybridSearch(rows, 1, self.root, encoder=encoder,
            reranker=lambda query, texts: [100 if "LSTM" in text else 0 for text in texts])
        result = first.search(["信息流选择性控制"], limit=1)
        self.assertTrue(result["semantic_used"])
        self.assertTrue(result["rerank_used"])
        self.assertEqual(result["items"][0]["source_id"], "daily-brief:1")
        second = HybridSearch(rows, 1, self.root, encoder=encoder)
        again = second.search(["门控"], limit=1)
        self.assertGreater(again["vector_cache_hits"], 0)
        changed = HybridSearch([source(text="新版本：主成分分析的方差与投影")], 1, self.root, encoder=encoder)
        fresh = changed.search(["主成分"], limit=1)
        self.assertEqual(fresh["vector_cache_hits"], 0)
        self.assertNotIn("LSTM", fresh["items"][0]["text"])

    def test_optional_semantic_failure_is_visible_and_lexical_still_works(self):
        with patch("run.services.sparky_search.semantic_encoder", side_effect=RuntimeError("Not prepared")):
            result = HybridSearch([source()], 1, self.root).search(["LSTM 门控"])
        self.assertIn("semantic_retrieval", result["unavailable"])
        self.assertFalse(result["semantic_used"])
        self.assertEqual(result["items"][0]["source_id"], "daily-brief:1")

    def test_exclusions_dates_dedup_and_empty_query_are_bounded(self):
        rows = [source(), source("daily-brief:2", "2026-08-01"), source("elite:1", kind="elite", text="门控思想")]
        search = HybridSearch(rows, 1, self.root, semantic=False)
        scoped = search.search(["LSTM", "LSTM"], exclude_ids=["daily-brief:1"], date_scope="2026-08-01")
        self.assertEqual([r["source_id"] for r in scoped["items"]], ["daily-brief:2"])
        self.assertEqual(search.search([""])["items"], [])
        self.assertEqual(len(scoped["queries"]), 1)


if __name__ == "__main__": unittest.main()
