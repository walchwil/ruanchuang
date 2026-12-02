"""Offline scoped retrieval measurements; synthetic fixtures are not production TTFT."""
import json
import os
from pathlib import Path
import sys
import tempfile
import time
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path[:0] = [str(ROOT), str(ROOT / "knowledge_tree")]
os.environ.update(KNOWLEDGE_TREE_EMBEDDING_MODE="hash", HF_HUB_OFFLINE="1")
from learning_qa import LearningQASystem
from knowledge_tree.retrieval_metrics import summarize_cases


def main():
    folder = Path(tempfile.mkdtemp(prefix="classroom-retrieval-", dir=ROOT / "data/test"))
    with patch.object(LearningQASystem, "_init_llm_client"):
        qa = LearningQASystem(chroma_path=str(folder / "vectors"), owned=True)
    nodes = [
        ("conditional", "条件概率", "P(B|A)的方向不能直接倒置。"),
        ("bayes", "贝叶斯后验", "P(A|B)=P(B|A)P(A)/P(B)，后验连接先验与似然。"),
        ("matrix", "矩阵乘法", "矩阵乘法由行与列的内积组成。"),
        ("gradient", "梯度下降", "沿负梯度方向更新参数。"),
    ]
    documents = [title + "\n" + content for _, title, content in nodes]
    metadata = [{"userId": 1, "mapId": 1, "rootId": "classroom", "nodeId": identity,
        "path": "概率 > " + title if identity in ("conditional", "bayes") else "数学 > " + title}
        for identity, title, _ in nodes]
    qa.qa_search.add_documents(documents, metadata, [row[0] for row in nodes])
    qa.qa_search.add_documents(["贝叶斯后验 foreign account secret"],
        [{"userId": 2, "mapId": 2, "rootId": "classroom", "nodeId": "bayes", "path": "概率 > 贝叶斯后验"}], ["foreign-secret"])
    history = [{"query": "为什么不能反过来？", "answer": "条件概率的方向不同。", "node_id": "conditional", "node_title": "条件概率"}]
    history += [{"query": f"力学插入问题{i}", "answer": "力学解释", "node_title": "力学"} for i in range(8)]
    cases = [("bayes", "贝叶斯后验", "这里为什么要乘？", ["bayes", "conditional"]),
        ("conditional", "条件概率", "它的方向是啥？", ["conditional"]),
        ("matrix", "矩阵乘法", "这步怎么乘？", ["matrix"]),
        ("gradient", "梯度下降", "为啥是减？", ["gradient"])]
    measurements = []
    qa.generate_answer = lambda **kwargs: "No cloud call in retrieval measurement"
    for identity, title, query, relevant in cases:
        # One warm-up, then ten measured preparations per case.
        for iteration in range(11):
            qa.restore_conversation_history(history)
            started = time.perf_counter()
            result = qa.answer(query, generate_analysis=False, save_analysis=False,
                node_context={"user_id": 1, "map_id": 1, "tree_id": "classroom", "node_id": identity,
                    "node_title": title, "node_path": ("概率 > " if identity in ("bayes", "conditional") else "数学 > ") + title}, trajectory=history)
            elapsed = (time.perf_counter() - started) * 1000
            assert "foreign-secret" not in result["retrieved_node_ids"]
            if iteration:
                measurements.append({"case": identity, "retrieved_ids": result["retrieved_node_ids"],
                    "relevant_ids": relevant, "latency_ms": elapsed})
    report = {"scope": "synthetic offline Chroma/hash retrieval preparation only; excludes HTTP, SQL hydration and cloud TTFT",
        "samples": len(measurements), "metrics": summarize_cases(measurements, k=3), "cases": measurements}
    (folder / "report.json").write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps({k: v for k, v in report.items() if k != "cases"}, ensure_ascii=False))
    print("REPORT", folder / "report.json")
    from chromadb.api.client import SharedSystemClient
    for system in list(SharedSystemClient._identifier_to_system.values()): system.stop()
    SharedSystemClient.clear_system_cache()


if __name__ == "__main__": main()
