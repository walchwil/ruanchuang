"""Measure actual BM25/hybrid/rerank search, with cold cost separated from warm queries."""
import argparse
import json
import math
import os
from pathlib import Path
from statistics import mean, median
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from dotenv import load_dotenv
load_dotenv(ROOT / ".env")
from run.services.sparky_search import HybridSearch, digest
from knowledge_tree.retrieval_metrics import summarize_cases


def ndcg(retrieved, relevant, k):
    gold = set(relevant)
    dcg = sum((1 if identity in gold else 0) / math.log2(rank + 2) for rank, identity in enumerate(retrieved[:k]))
    ideal = sum(1 / math.log2(rank + 2) for rank in range(min(k, len(gold))))
    return dcg / ideal if ideal else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dataset", type=Path, default=ROOT / "test/fixtures/sparky_retrieval.json")
    parser.add_argument("--mode", choices=["bm25", "hybrid", "rerank"], default="hybrid")
    parser.add_argument("--repeat", type=int, default=5)
    parser.add_argument("--k", type=int, default=5)
    parser.add_argument("--distractors", type=int, default=0)
    parser.add_argument("--output", type=Path, default=ROOT / "outputs/sparky-search-benchmark.json")
    args = parser.parse_args()
    if args.repeat < 1 or args.k < 1: parser.error("repeat and k must be positive")
    dataset = json.loads(args.dataset.read_text(encoding="utf-8"))
    sources = [{"source_id": row["id"], "kind": row["kind"], "target_date": "2026-08-09", "title": row["title"],
        "text": row["text"], "revision": digest(row), "payload": {}} for row in dataset["sources"]]
    for index in range(args.distractors):
        sources.append({"source_id": f"distractor:{index}", "kind": "brief", "target_date": "2026-08-02",
            "title": f"历史课堂{index}", "text": f"实验记录{index}：测量物体质量和距离，整理实验仪器与误差单位。",
            "revision": digest(index), "payload": {}})
    if args.mode != "rerank": os.environ["SPARKY_RERANK_MODEL"] = ""
    elif not os.getenv("SPARKY_RERANK_MODEL"): parser.error("rerank mode requires SPARKY_RERANK_MODEL and prepared weights")
    started = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="sparky-benchmark-") as temporary:
        search = HybridSearch(sources, 1, temporary, semantic=args.mode != "bm25")
        first = search.search(dataset["cases"][0]["queries"], limit=args.k)
        cold_ms = (time.perf_counter() - started) * 1000
        if args.mode != "bm25" and not first.get("semantic_used"):
            raise RuntimeError("Semantic model not ready; run scripts/setup_sparky_search.py --download")
        if args.mode == "rerank" and not first.get("rerank_used"): raise RuntimeError("Reranker not ready")
        rows = []
        for case in dataset["cases"]:
            search.search(case["queries"], limit=args.k)
            for _ in range(args.repeat):
                result = search.search(case["queries"], limit=args.k)
                rows.append({"case": case["id"], "retrieved_ids": [row["source_id"] for row in result["items"]],
                    "relevant_ids": case["relevant_ids"], "latency_ms": result["latency_ms"]})
        metrics = summarize_cases(rows, args.k)
        metrics.update(ndcg_at_k=mean(ndcg(row["retrieved_ids"], row["relevant_ids"], args.k) for row in rows),
            p50_latency_ms=median(row["latency_ms"] for row in rows))
        report = {"scope": dataset.get("scope", "supplied relevance dataset"), "mode": args.mode,
            "embedding_model": os.getenv("SPARKY_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5"),
            "rerank_model": os.getenv("SPARKY_RERANK_MODEL") or None, "source_count": len(sources),
            "samples": len(rows), "k": args.k, "cold_start_ms": round(cold_ms, 2), "metrics": metrics,
            "latency_scope": "local corpus indexing/search only; excludes SQL/HTTP and generation",
            "cases": rows}
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(json.dumps({key: value for key, value in report.items() if key != "cases"}, ensure_ascii=False))
        print("REPORT", args.output)


if __name__ == "__main__": main()
