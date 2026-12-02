"""Prepare/verify search weights outside requests. Downloads require the explicit --download flag."""
import argparse
import json
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true")
    parser.add_argument("--embedding-model")
    parser.add_argument("--rerank-model")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    os.environ["HF_HOME"] = str(ROOT / "data/models/huggingface")
    os.environ["HF_HUB_OFFLINE"] = "0" if args.download else "1"
    if args.embedding_model: os.environ["SPARKY_EMBEDDING_MODEL"] = args.embedding_model
    if args.rerank_model: os.environ["SPARKY_RERANK_MODEL"] = args.rerank_model
    if args.download:
        from sentence_transformers import SentenceTransformer, CrossEncoder
        from knowledge_tree.chroma_search import embedding_device
        SentenceTransformer(os.getenv("SPARKY_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5"), device=embedding_device())
        if os.getenv("SPARKY_RERANK_MODEL"):
            CrossEncoder(os.environ["SPARKY_RERANK_MODEL"], device=embedding_device())
    from run.services.sparky_search import prewarm_search
    status = prewarm_search()
    print(json.dumps(status, ensure_ascii=False))
    return 0 if status["prewarm_status"] == "ready" else 1


if __name__ == "__main__": raise SystemExit(main())
