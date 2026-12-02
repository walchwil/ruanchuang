"""Small offline metrics for structure-aware retrieval experiments."""

from __future__ import annotations

import math
from statistics import mean
from typing import Any, Iterable, Mapping, Sequence


def recall_at_k(retrieved_ids: Sequence[str], relevant_ids: Iterable[str], k: int) -> float:
    relevant = {str(item) for item in relevant_ids}
    if not relevant or k <= 0:
        return 0.0
    return len(relevant.intersection(str(item) for item in retrieved_ids[:k])) / len(relevant)


def reciprocal_rank(retrieved_ids: Sequence[str], relevant_ids: Iterable[str]) -> float:
    relevant = {str(item) for item in relevant_ids}
    for rank, item in enumerate(retrieved_ids, start=1):
        if str(item) in relevant:
            return 1.0 / rank
    return 0.0


def summarize_cases(cases: Iterable[Mapping[str, Any]], k: int = 5) -> dict[str, float]:
    rows = list(cases)
    if not rows:
        return {"recall_at_k": 0.0, "mrr": 0.0, "mean_latency_ms": 0.0, "p95_latency_ms": 0.0}

    recalls = [recall_at_k(row.get("retrieved_ids", []), row.get("relevant_ids", []), k) for row in rows]
    ranks = [reciprocal_rank(row.get("retrieved_ids", []), row.get("relevant_ids", [])) for row in rows]
    latencies = sorted(float(row.get("latency_ms", 0) or 0) for row in rows)
    p95_index = min(len(latencies) - 1, max(0, math.ceil(len(latencies) * 0.95) - 1))
    return {
        "recall_at_k": mean(recalls),
        "mrr": mean(ranks),
        "mean_latency_ms": mean(latencies),
        "p95_latency_ms": latencies[p95_index],
    }
