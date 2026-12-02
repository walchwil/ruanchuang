"""Check the actual owned embedding path before accepting classroom questions."""
import argparse
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--download", action="store_true", help="Prepare the model once; default check is offline")
    parser.add_argument("--require-cuda", action="store_true", help="Fail unless the real semantic model encodes on CUDA")
    args = parser.parse_args()
    from dotenv import load_dotenv
    load_dotenv(ROOT / ".env")
    os.environ["HF_HOME"] = str(ROOT / "data/models/huggingface")
    os.environ["TORCH_HOME"] = str(ROOT / "data/models/torch")
    os.environ["HF_HUB_OFFLINE"] = "0" if args.download else "1"
    from knowledge_tree.chroma_search import get_owned_embedding_function, owned_collection_name
    try:
        embedding = get_owned_embedding_function()
        vectors = embedding(["知识树课堂语义检索运行检查"])
        mode = os.getenv("KNOWLEDGE_TREE_EMBEDDING_MODE", "").strip().lower()
        dimensions = int(os.getenv("KNOWLEDGE_TREE_HASH_EMBED_DIM", "384")) if mode == "hash" else 512
        if len(vectors) != 1 or len(vectors[0]) != dimensions:
            raise RuntimeError("Unexpected knowledge embedding dimensions")
        device = str(next(embedding._model.parameters()).device) if mode != "hash" else "hash fixture"
        if args.require_cuda and not device.startswith("cuda"):
            raise RuntimeError("Knowledge semantic model is not running on CUDA")
        print(f"Python environment: {sys.executable}", flush=True)
        if mode != "hash":
            import torch
            print(f"Torch: {torch.__version__}; model device: {device}", flush=True)
            if device.startswith("cuda"):
                print(f"GPU: {torch.cuda.get_device_name()}", flush=True)
        print(f"Knowledge retrieval ready: {owned_collection_name()}, {dimensions} dimensions, {device}", flush=True)
    except Exception as error:
        # Keep provider/environment details out of console output.
        print(f"Knowledge retrieval unavailable ({type(error).__name__}). Run scripts/setup-knowledge-tree.ps1; details are retained in the exception cause.", flush=True)
        return 1
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
