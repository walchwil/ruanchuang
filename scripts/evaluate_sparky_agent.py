"""Synthetic LSTM/Gated Attention smoke case. --live uses the configured text provider."""
import argparse
import json
from pathlib import Path
import sys
import tempfile
import time

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from run.services.sparky_agent import SparkyAgent
from run.services.sparky_search import digest


class SyntheticSources:
    def __init__(self, root, rows):
        self.root, self.rows = Path(root), rows
        self.owner, self.unavailable, self.history_reads = 1, [], 0

    def all(self):
        self.history_reads += 1
        return self.rows

    def read_details(self, row, focus):
        return row


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--live", action="store_true")
    parser.add_argument("--output", type=Path)
    args = parser.parse_args()
    # Loads configuration without printing credentials or reading student records.
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    brief = ("今天第一次学习LSTM。输入门决定当前输入有多少写入记忆，遗忘门决定旧记忆保留多少，"
        "输出门调节记忆向输出暴露多少。门由输入和隐藏状态经过可学习参数及sigmoid计算，"
        "通常产生0到1的权重，与被控制的信息逐元素相乘。关键是选择性保留、写入和读取信息。")
    elite = "门控把固定的信息通路变成可学习的选择策略，让模型根据当前情境调节信息通过量。"
    rows = [{"source_id": identity, "kind": kind, "target_date": "2026-08-09",
        "title": title, "text": text, "revision": digest(text), "payload": {}}
        for identity, kind, title, text in [
            ("daily-brief:synthetic", "brief", "LSTM的基本原理", brief),
            ("elite:synthetic", "elite", "可学习的信息流控制", elite)]]
    images = [{"extracted": {"summary": "注意力中的可学习门控",
        "ocr_text": "Gated Attention在注意力输出后加入可学习的sigmoid门，按当前输入动态调节各特征的通过量。门控提供非线性的信息筛选机制。",
        "questions_issues": ["为什么注意力已经选择了信息，还需要门？我刚开始学深度学习。"]}}]
    began = time.perf_counter()
    with tempfile.TemporaryDirectory(prefix="sparky-synthetic-") as folder:
        provider = SyntheticSources(folder, rows)
        try:
            result = SparkyAgent(provider, Path(folder) / "graph", mock=not args.live).run(
                date_a="2026-09-07", date_b="2026-08-09", screenshots=images, sources=rows)
        except Exception as error:
            print(json.dumps({"status": "failed", "error_type": type(error).__name__,
                "latency_ms": round((time.perf_counter() - began) * 1000, 2)}))
            return 1
        report = {"scope": "synthetic smoke case; critic scores are not human gold judgments",
            "live": args.live, "history_reads": provider.history_reads,
            "latency_ms": round((time.perf_counter() - began) * 1000, 2), "result": result}
    encoded = json.dumps(report, ensure_ascii=False, indent=2)
    if args.output:
        args.output.parent.mkdir(parents=True, exist_ok=True)
        args.output.write_text(encoded, encoding="utf-8")
    print(encoded)
    return 0


if __name__ == "__main__": raise SystemExit(main())
