"""
ChromaDB 上下文压缩模块 v2
支持对话历史感知的上下文压缩
"""
from skill.responses_api import response_request, response_text
import chromadb
from chromadb.utils import embedding_functions
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field
from datetime import datetime
import os
import re
import hashlib
import math
import logging
import threading
from pathlib import Path

# Model caches belong with project data (D: on this Windows workstation).
_model_directory = Path(__file__).resolve().parents[1] / "data" / "models"
os.environ.setdefault("HF_HOME", str(_model_directory / "huggingface"))
os.environ.setdefault("TORCH_HOME", str(_model_directory / "torch"))
os.environ.setdefault("CUDA_CACHE_PATH", str(_model_directory / "cuda-cache"))

# ============ 配置 ============
EMBEDDING_MODEL = "BAAI/bge-small-zh-v1.5"
DEFAULT_CHROMA_PATH = os.getenv("KNOWLEDGE_TREE_CHROMA_PATH", "./chroma_db")
DEFAULT_COLLECTION = "concepts"

# 初始化
_embedding_function = None
_chroma_clients: Dict[str, Any] = {}
_owned_embedding_function = None
# Transformers model loading uses shared initialization state; serialize cold loads.
_embedding_init_lock = threading.RLock()
_chroma_client_lock = threading.Lock()


def embedding_device() -> str:
    Path(os.environ["CUDA_CACHE_PATH"]).mkdir(parents=True, exist_ok=True)
    import torch
    device = os.getenv("KNOWLEDGE_TREE_EMBEDDING_DEVICE", "auto").strip().lower()
    if device == "auto":
        return "cuda" if torch.cuda.is_available() else "cpu"
    if device not in {"cpu", "cuda"}:
        raise ValueError("KNOWLEDGE_TREE_EMBEDDING_DEVICE must be auto, cuda or cpu")
    if device == "cuda" and not torch.cuda.is_available():
        raise RuntimeError("CUDA embedding requested but the GPU runtime is unavailable")
    return device


def owned_collection_name(prefix: str = "owned_knowledge_maps") -> str:
    # Separate vector spaces: a hash smoke test must never contaminate semantic vectors.
    mode = str(os.getenv("KNOWLEDGE_TREE_EMBEDDING_MODE", "")).strip().lower()
    suffix = f"hash_{int(os.getenv('KNOWLEDGE_TREE_HASH_EMBED_DIM', '384'))}" if mode == "hash" else "bge_small_zh_v1_5"
    return f"{prefix}_{suffix}"


def get_owned_embedding_function():
    with _embedding_init_lock:
        return _get_owned_embedding_function_locked()


def _get_owned_embedding_function_locked():
    global _owned_embedding_function
    if _owned_embedding_function is None:
        if str(os.getenv("KNOWLEDGE_TREE_EMBEDDING_MODE", "")).strip().lower() == "hash":
            _owned_embedding_function = get_embedding_function()
        else:
            # Keep the durable job pending when the configured model is unavailable.
            # Switching vector spaces silently would make subsequent queries incorrect.
            try:
                _owned_embedding_function = embedding_functions.SentenceTransformerEmbeddingFunction(
                    model_name=EMBEDDING_MODEL, device=embedding_device())
            except Exception as error:
                logging.getLogger(__name__).exception("Knowledge semantic encoder initialization failed")
                # Missing model/runtime is a service failure, not an invalid user question.
                raise RuntimeError("Knowledge retrieval is not ready; run scripts/setup-knowledge-tree.ps1 on the server") from error
    return _owned_embedding_function


def get_embedding_function():
    """获取 embedding 函数（延迟加载）"""
    with _embedding_init_lock:
        return _get_embedding_function_locked()


def _get_embedding_function_locked():
    global _embedding_function
    if _embedding_function is None:

        # 可选：强制使用离线 hash embedding（避免任何外网依赖）
        mode = str(os.getenv("KNOWLEDGE_TREE_EMBEDDING_MODE", "")).strip().lower()

        class _HashEmbeddingFunction:
            """本地离线 embedding：基于 token 哈希的稀疏计数向量。

            说明：
            - 优点：完全离线、无外部依赖、稳定可复现。
            - 缺点：语义效果不如 bge 等模型，但足够支撑链路跑通与基本召回。
            """

            def __init__(self, dim: int = 384):
                self.dim = int(dim)

            def name(self) -> str:
                return f"hash-embedding-{self.dim}"

            def _normalize_vectors(self, vecs: Any) -> List[List[float]]:
                if hasattr(vecs, "tolist"):
                    vecs = vecs.tolist()
                if vecs is None:
                    return []
                if isinstance(vecs, list) and vecs and isinstance(vecs[0], (int, float)):
                    return [[float(x) for x in vecs]]
                if isinstance(vecs, list) and vecs and isinstance(vecs[0], list):
                    return [[float(x) for x in row] for row in vecs]
                return []

            def embed_query(self, input: Any, **kwargs) -> List[List[float]]:
                return self._normalize_vectors(self(input if isinstance(input, list) else [input]))

            def embed_documents(self, input: List[str], **kwargs) -> List[List[float]]:
                return self._normalize_vectors(self(list(input)))

            def __call__(self, input: List[str]) -> List[List[float]]:  # chromadb expects __call__
                vectors: List[List[float]] = []
                for text in input:
                    vec = [0.0] * self.dim
                    s = "" if text is None else str(text)
                    s = s.strip()
                    # 兼容中英文：中文单字 + 英文/数字连续串
                    tokens = re.findall(r"[\u4e00-\u9fff]|[a-zA-Z0-9_]+", s)
                    for tok in tokens:
                        h = hashlib.sha256(tok.encode("utf-8")).digest()
                        idx = int.from_bytes(h[:4], "little") % self.dim
                        sign = -1.0 if (h[4] & 1) else 1.0
                        vec[idx] += sign

                    # L2 normalize
                    norm = math.sqrt(sum(v * v for v in vec))
                    if norm > 0:
                        vec = [v / norm for v in vec]
                    vectors.append(vec)
                return vectors

        if mode == "hash":
            _embedding_function = _HashEmbeddingFunction(dim=int(os.getenv("KNOWLEDGE_TREE_HASH_EMBED_DIM", "384") or "384"))
            return _embedding_function

        # 默认优先 SentenceTransformer（可能在首次 __call__ 时触发 HuggingFace 下载）。
        # 为避免“初始化成功但调用失败”的情况，这里实现 call-time fallback。

        hash_fallback = _HashEmbeddingFunction(dim=int(os.getenv("KNOWLEDGE_TREE_HASH_EMBED_DIM", "384") or "384"))

        class _LazyFallbackEmbeddingFunction:
            def __init__(self, primary, fallback):
                self._primary = primary
                self._fallback = fallback
                self._using_fallback = False

            def name(self) -> str:
                # chromadb 可能会在日志/telemetry 中调用 embedding_function.name()
                if self._using_fallback:
                    try:
                        n = getattr(self._fallback, "name", None)
                        return n() if callable(n) else (str(n) if n is not None else "hash-embedding")
                    except Exception:
                        return "hash-embedding"

                try:
                    n = getattr(self._primary, "name", None)
                    return n() if callable(n) else (str(n) if n is not None else "sentence-transformer")
                except Exception:
                    return "sentence-transformer"

            def _normalize_vectors(self, vecs: Any) -> List[List[float]]:
                if hasattr(vecs, "tolist"):
                    vecs = vecs.tolist()
                if vecs is None:
                    return []
                if isinstance(vecs, list) and vecs and isinstance(vecs[0], (int, float)):
                    return [[float(x) for x in vecs]]
                if isinstance(vecs, list) and vecs and isinstance(vecs[0], list):
                    return [[float(x) for x in row] for row in vecs]
                return []

            def embed_query(self, input: Any, **kwargs) -> List[List[float]]:
                # 统一走 __call__，保证触发 call-time fallback
                return self._normalize_vectors(self(input if isinstance(input, list) else [input]))

            def embed_documents(self, input: List[str], **kwargs) -> List[List[float]]:
                return self._normalize_vectors(self(list(input)))

            def __call__(self, input: List[str]) -> List[List[float]]:
                global _embedding_function
                if self._using_fallback:
                    return self._fallback(input)
                try:
                    return self._primary(input)
                except Exception as e:
                    # 网络/代理/HF 下载失败等，自动切换到离线 hash embedding
                    self._using_fallback = True
                    _embedding_function = self._fallback
                    print(f"⚠️ SentenceTransformer embedding 调用失败，已切换到离线 hash embedding: {e}")
                    return self._fallback(input)

        if "HF_HUB_OFFLINE" not in os.environ:
            os.environ["HF_HUB_OFFLINE"] = "0"

        try:
            st = embedding_functions.SentenceTransformerEmbeddingFunction(
                model_name=EMBEDDING_MODEL, device=embedding_device())
            _embedding_function = _LazyFallbackEmbeddingFunction(st, hash_fallback)
        except Exception as e:
            print(f"⚠️ SentenceTransformerEmbeddingFunction 初始化失败，将直接使用离线 hash embedding: {e}")
            _embedding_function = hash_fallback
    return _embedding_function


def get_chroma_client(path: str = DEFAULT_CHROMA_PATH):
    """获取或创建 ChromaDB 客户端"""
    with _chroma_client_lock:
        return _get_chroma_client_locked(path)


def _get_chroma_client_locked(path: str):
    host = os.getenv("KNOWLEDGE_TREE_CHROMA_HOST")
    normalized_path = (f"http://{host}:{os.getenv('KNOWLEDGE_TREE_CHROMA_PORT', '8000')}" if host else
        os.path.abspath(os.path.expanduser(str(path or DEFAULT_CHROMA_PATH))))
    client = _chroma_clients.get(normalized_path)
    if client is None:
        if host:
            client = chromadb.HttpClient(host=host, port=int(os.getenv("KNOWLEDGE_TREE_CHROMA_PORT", "8000")),
                ssl=os.getenv("KNOWLEDGE_TREE_CHROMA_SSL", "0") == "1")
        else:
            os.makedirs(normalized_path, exist_ok=True)
            client = chromadb.PersistentClient(path=normalized_path)
        _chroma_clients[normalized_path] = client
    return client


# ============ 数据类 ============
@dataclass
class Message:
    """对话消息"""
    role: str  # "user" 或 "assistant"
    content: str
    timestamp: datetime = field(default_factory=datetime.now)


@dataclass
class ContextResult:
    """上下文压缩结果"""
    query: str
    documents: List[str]
    scores: List[float]
    conversation_history: List[Message] = None
    reformulated_query: str = None  # 重构后的查询
    metadatas: List[Dict[str, Any]] = None
    ids: List[str] = None
    distances: List[float] = None


# ============ 对话历史管理器 ============
class ConversationHistory:
    """
    对话历史管理器
    维护用户和助手之间的对话历史
    """

    def __init__(self, max_turns: int = 10):
        """
        初始化对话历史

        Args:
            max_turns: 最多保存的对话轮数
        """
        self.messages: List[Message] = []
        self.max_turns = max_turns

    def add_user_message(self, content: str):
        """添加用户消息"""
        self.messages.append(Message(role="user", content=content))
        self._trim()

    def add_assistant_message(self, content: str):
        """添加助手消息"""
        self.messages.append(Message(role="assistant", content=content))
        self._trim()

    def _trim(self):
        """裁剪超出的消息"""
        if len(self.messages) > self.max_turns * 2:
            self.messages = self.messages[-(self.max_turns * 2):]

    def get_history(self, last_n: int = None) -> List[Message]:
        """获取对话历史"""
        if last_n is None:
            return self.messages
        return self.messages[-last_n:]

    def get_last_query(self) -> str:
        """获取上一轮用户的问题"""
        for msg in reversed(self.messages):
            if msg.role == "user":
                return msg.content
        return ""

    def get_context_for_compression(self) -> str:
        """获取用于上下文压缩的对话历史字符串"""
        if not self.messages:
            return ""

        history_str = "对话历史:\n"
        for msg in self.messages:
            role = "用户" if msg.role == "user" else "助手"
            history_str += f"{role}: {msg.content}\n"

        return history_str

    def clear(self):
        """清空对话历史"""
        self.messages = []


# ============ 查询重构器 ============
class QueryReformulator:
    """
    查询重构器
    根据对话历史重构当前查询，使其包含上下文信息
    """

    def __init__(self, llm_client=None):
        self.llm_client = llm_client

    def reformulate(self, query: str, history: List[Message]) -> str:
        """
        重构查询

        Args:
            query: 当前查询
            history: 对话历史

        Returns:
            重构后的查询
        """
        if not history:
            return query

        # 构建上下文
        context = self._build_context(query, history)

        # 如果有 LLM，使用 LLM 重构
        if self.llm_client:
            return self._llm_reformulate(query, context)

        # 否则使用简单规则重构
        return self._rule_based_reformulate(query, history)

    def _build_context(self, query: str, history: List[Message]) -> str:
        """构建上下文"""
        recent = history[-6:]  # 最近3轮对话
        context = "最近对话:\n"
        for msg in recent:
            role = "用户" if msg.role == "user" else "助手"
            context += f"{role}: {msg.content}\n"
        context += f"\n当前问题: {query}"
        return context

    def _rule_based_reformulate(self, query: str, history: List) -> str:
        """基于规则的查询重构"""
        # 检测代词指代
        pronouns = ["它", "这个", "那个", "刚才", "之前", "上述"]
        has_pronoun = any(p in query for p in pronouns)

        if has_pronoun and history:
            # 获取上一轮用户问题
            last_query = ""
            for msg in reversed(history):
                if msg.role == "user" and msg.content != query:
                    last_query = msg.content
                    break

            if last_query:
                # 简单拼接上下文
                return f"{last_query} {query}"

        return query

    def _llm_reformulate(self, query: str, context: str) -> str:
        """使用 LLM 重构查询"""
        prompt = f"""请根据对话历史，重构当前问题，使其包含必要的上下文信息。

{context}

请直接给出重构后的问题，不要添加解释。"""

        try:
            from skill.text_models import text_model
            response = self.llm_client.responses.create(
                model=text_model(chat=True),
                **response_request([{"role": "user", "content": prompt}]),
                max_output_tokens=200,
                store=False,
            )
            return response_text(response).strip()
        except Exception as e:
            print(f"LLM 重构失败: {e}")
            return query


# ============ 上下文压缩检索器 ============
class ContextualCompressionSearch:
    """
    带上下文压缩的检索器
    支持对话历史感知的检索
    """

    def __init__(
        self,
        collection_name: str = DEFAULT_COLLECTION,
        chroma_path: str = DEFAULT_CHROMA_PATH,
        max_history_turns: int = 10,
        embedding_function=None,
    ):
        self.client = get_chroma_client(chroma_path)
        self.collection_name = collection_name

        # 获取或创建集合
        self.collection = self.client.get_or_create_collection(
            name=collection_name,
            embedding_function=embedding_function or get_embedding_function()
        )

        # 对话历史
        self.conversation_history = ConversationHistory(max_turns=max_history_turns)

        # 查询重构器
        self.query_reformulator = QueryReformulator()

        # LLM 客户端
        self.llm_client = None

    def set_llm_client(self, client, enable_query_rewrite: bool = False):
        """设置 LLM 客户端"""
        self.llm_client = client
        # 查询改写会在最终回答前额外调用一次大模型，默认使用本地规则，
        # 让结构上下文直接进入一次检索请求，降低课堂场景 TTFT。
        self.query_reformulator.llm_client = client if enable_query_rewrite else None

    # ============ 文档操作 ============
    def add_documents(
        self,
        documents: List[str],
        metadatas: Optional[List[Dict]] = None,
        ids: Optional[List[str]] = None
    ) -> List[str]:
        """添加文档"""
        explicit_ids = ids is not None
        if ids is None:
            ids = [f"doc_{i}" for i in range(len(documents))]

        # 上传知识树时传入稳定 ID，使用 upsert 避免重复入库；旧调用未传 ID 时保留 add 行为。
        write = self.collection.upsert if explicit_ids else self.collection.add
        if metadatas is None:
            write(documents=documents, ids=ids)
        else:
            write(documents=documents, metadatas=metadatas, ids=ids)
        return ids

    def add_pdf_content(
        self,
        sentences: List[str],
        source: str = "pdf"
    ) -> List[str]:
        """添加 PDF 内容"""
        metadatas = [{"source": source, "index": i} for i in range(len(sentences))]
        return self.add_documents(sentences, metadatas)

    def delete_documents(self, ids: List[str]):
        """删除文档"""
        self.collection.delete(ids=ids)

    def clear_collection(self):
        """清空集合"""
        self.client.delete_collection(name=self.collection_name)
        self.collection = self.client.get_or_create_collection(
            name=self.collection_name,
            embedding_function=get_embedding_function()
        )

    def get_document_count(self) -> int:
        """获取文档数量"""
        return self.collection.count()

    # ============ 搜索功能 ============
    def search(
        self,
        query: str,
        n_results: int = 5,
        include_history: bool = False,
        where: Optional[Dict[str, Any]] = None,
    ) -> Dict[str, Any]:
        """
        基础向量搜索

        Args:
            query: 查询文本
            n_results: 返回结果数量
            include_history: 是否包含对话历史

        Returns:
            搜索结果字典
        """
        query_kwargs = {"query_texts": [query], "n_results": n_results}
        if where:
            query_kwargs["where"] = where
        results = self.collection.query(**query_kwargs)

        def _first_or_empty(v: Any) -> list:
            # chroma 通常返回 List[List[...]]；但在异常/空结果时可能返回 []
            if isinstance(v, list) and v:
                return v[0] if v[0] is not None else []
            return []

        return {
            "query": query,
            "documents": _first_or_empty(results.get("documents")),
            "distances": _first_or_empty(results.get("distances")),
            "metadatas": _first_or_empty(results.get("metadatas")),
            "ids": _first_or_empty(results.get("ids"))
        }

    def search_with_context(
        self,
        query: str,
        n_results: int = 5,
        n_after_compression: int = 3,
        use_history: bool = True,
        use_compression: bool = True,
        query_context: str = "",
        where: Optional[Dict[str, Any]] = None,
        structural_node_id: str = "",
        structural_path: str = "",
    ) -> ContextResult:
        """
        带上下文压缩的搜索（考虑对话历史）

        Args:
            query: 当前查询
            n_results: 初始检索数量
            n_after_compression: 压缩后保留数量
            use_history: 是否使用对话历史
            use_compression: 是否使用上下文压缩

        Returns:
            ContextResult: 包含重构查询和压缩结果
        """
        # 1. 记录用户问题
        if use_history:
            self.conversation_history.add_user_message(query)

        # 2. 重构查询（融入历史上下文）
        reformulated_query = query
        if use_history and self.conversation_history.messages:
            reformulated_query = self.query_reformulator.reformulate(
                query,
                self.conversation_history.messages
            )

        # 3. 将节点路径和前序轨迹拼入检索查询，避免额外的大模型改写调用。
        retrieval_query = reformulated_query
        if query_context:
            retrieval_query = f"{reformulated_query}\n结构上下文：\n{query_context}"

        query_kwargs = {"query_texts": [retrieval_query], "n_results": n_results}
        if where:
            query_kwargs["where"] = where
        results = self.collection.query(**query_kwargs)

        def _first_or_empty(v: Any) -> list:
            if isinstance(v, list) and v:
                return v[0] if v[0] is not None else []
            return []

        documents = _first_or_empty(results.get("documents"))
        distances = _first_or_empty(results.get("distances"))
        metadatas = _first_or_empty(results.get("metadatas"))
        ids = _first_or_empty(results.get("ids"))

        if structural_node_id:
            try:
                exact = self.collection.get(
                    where={"$and": [where, {"nodeId": str(structural_node_id)}]} if where else {"nodeId": str(structural_node_id)},
                    include=["documents", "metadatas"],
                )
                exact_documents = exact.get("documents") or []
                exact_metadatas = exact.get("metadatas") or []
                exact_ids = exact.get("ids") or []
                for index, document in enumerate(exact_documents):
                    exact_id = exact_ids[index] if index < len(exact_ids) else ""
                    if exact_id and exact_id in ids:
                        continue
                    documents.insert(index, document)
                    metadatas.insert(index, exact_metadatas[index] if index < len(exact_metadatas) else {})
                    ids.insert(index, exact_id)
                    distances.insert(index, 0.0)
            except Exception:
                # 旧集合可能没有 nodeId 元数据，继续使用向量召回结果。
                pass

        # 在向量相似度相近时给当前节点、同一路径和显式关联节点加权。
        # 这是纯本地计算，不增加一次模型调用。
        if documents and metadatas:
            node_id = str(structural_node_id or "").strip()
            path_tokens = {
                token.strip().lower()
                for token in re.split(r"[>/]", str(structural_path or ""))
                if token.strip()
            }
            ranked = []
            for index, document in enumerate(documents):
                metadata = metadatas[index] if index < len(metadatas) else {}
                distance = float(distances[index]) if index < len(distances) else 1.0
                score = 1.0 / (1.0 + max(distance, 0.0))
                if node_id and str(metadata.get("nodeId") or "") == node_id:
                    score += 0.35
                if node_id and str(metadata.get("relatedNodeId") or "") == node_id:
                    score += 0.20
                metadata_path = {
                    token.strip().lower()
                    for token in re.split(r"[>/]", str(metadata.get("path") or ""))
                    if token.strip()
                }
                if path_tokens and metadata_path:
                    score += min(len(path_tokens & metadata_path) * 0.06, 0.18)
                ranked.append((score, document, distance, metadata, ids[index] if index < len(ids) else ""))
            ranked.sort(key=lambda item: item[0], reverse=True)
            documents = [item[1] for item in ranked]
            distances = [item[2] for item in ranked]
            metadatas = [item[3] for item in ranked]
            ids = [item[4] for item in ranked]

        if not documents:
            return ContextResult(
                query=query,
                reformulated_query=reformulated_query,
                documents=[],
                scores=[],
                conversation_history=self.conversation_history.get_history(),
                metadatas=[],
                ids=[],
                distances=[]
            )

        # 4. 上下文压缩
        if use_compression:
            documents = self._compress_documents(
                reformulated_query,
                documents,
                n_after_compression
            )
            scores = [1.0] * len(documents)
        else:
            scores = [1 - d for d in distances[:n_after_compression]]
            documents = documents[:n_after_compression]

        return ContextResult(
            query=query,
            reformulated_query=reformulated_query,
            documents=documents,
            scores=scores,
            conversation_history=self.conversation_history.get_history(),
            metadatas=metadatas[:len(documents)],
            ids=ids[:len(documents)],
            distances=distances[:len(documents)]
        )

    def _compress_documents(
        self,
        query: str,
        documents: List[str],
        top_k: int = 3
    ) -> List[str]:
        """Bound whole evidence blocks; sentence extraction can separate formulas from conditions."""
        from knowledge_tree.learning_memory import bounded_excerpt
        return [bounded_excerpt(doc, query, 6000)[0] for doc in documents[:top_k]]

    # ============ 对话管理 ============
    def answer_with_context(
        self,
        query: str,
        n_results: int = 5,
        include_answer: bool = True
    ) -> Dict[str, Any]:
        """
        带上下文的问答

        Args:
            query: 用户问题
            n_results: 检索数量
            include_answer: 是否将回答加入历史

        Returns:
            包含检索结果和对话历史的字典
        """
        # 执行搜索
        result = self.search_with_context(
            query=query,
            n_results=n_results,
            use_history=True,
            use_compression=True
        )

        if include_answer:
            # 这里可以调用 LLM 生成答案
            # 暂时只返回检索结果
            pass

        return {
            "query": query,
            "reformulated_query": result.reformulated_query,
            "documents": result.documents,
            "scores": result.scores,
            "history": [
                {"role": m.role, "content": m.content}
                for m in result.conversation_history
            ]
        }

    def clear_history(self):
        """清空对话历史"""
        self.conversation_history.clear()

    def get_history(self) -> List[Dict]:
        """获取对话历史"""
        return [
            {"role": m.role, "content": m.content, "time": m.timestamp.isoformat()}
            for m in self.conversation_history.messages
        ]


# ============ 便捷函数 ============
def create_search_instance(
    collection_name: str = DEFAULT_COLLECTION,
    chroma_path: str = DEFAULT_CHROMA_PATH
) -> ContextualCompressionSearch:
    """创建搜索实例"""
    return ContextualCompressionSearch(collection_name, chroma_path)


# ============ API 兼容函数 ============
def add_to_chroma(
    pdf_sentences: list,
    metadatas: Optional[List[Dict]] = None,
    collection_name: str = DEFAULT_COLLECTION
):
    """添加内容到向量库"""
    search = create_search_instance(collection_name)
    return search.add_documents(pdf_sentences, metadatas)


def search_chroma(
    question: str,
    n_results: int = 3,
    collection_name: str = DEFAULT_COLLECTION
):
    """搜索向量库"""
    search = create_search_instance(collection_name)
    result = search.search(question, n_results)
    return {
        "documents": [result["documents"]],
        "distances": [result["distances"]],
        "metadatas": [result["metadatas"]],
        "ids": [result["ids"]]
    }


if __name__ == "__main__":
    print("=== ChromaDB 对话上下文压缩测试 ===\n")

    # 创建搜索实例
    search = create_search_instance("test_context")

    # 添加测试文档
    test_docs = [
        "互信息 I(x;y) 表示两个随机变量之间的关联程度，定义为 I(x;y) = H(X) - H(X|Y)。",
        "条件互信息 I(x;y|z) 表示在已知 z 的条件下，x 和 y 之间的互信息。",
        "平均互信息 I(X;Y) 是互信息的数学期望，表示平均每个符号携带的互信息。",
        "平均条件互信息 I(X;Y|Z) 表示在已知 Z 的条件下，X 和 Y 之间的平均互信息。",
        "熵 H(X) 表示随机变量 X 的不确定性，H(X) = -∑P(x)logP(x)。",
    ]

    search.add_documents(test_docs)
    print(f"已添加 {len(test_docs)} 条文档\n")

    # 第一轮对话
    print("=" * 50)
    print("第一轮: 用户问 '什么是互信息'")
    print("=" * 50)
    result1 = search.answer_with_context("什么是互信息", n_results=3)
    print(f"原始查询: {result1['query']}")
    print(f"重构查询: {result1['reformulated_query']}")
    print("\n检索结果:")
    for i, doc in enumerate(result1['documents']):
        print(f"  {i+1}. {doc}")

    # 手动添加回答到历史（模拟）
    search.conversation_history.add_assistant_message(
        "互信息是信息论中的重要概念，表示两个随机变量之间的关联程度。"
    )

    # 第二轮对话（使用代词指代）
    print("\n" + "=" * 50)
    print("第二轮: 用户问 '它的公式是什么'")
    print("=" * 50)
    result2 = search.answer_with_context("它的公式是什么", n_results=3)
    print(f"原始查询: {result2['query']}")
    print(f"重构查询: {result2['reformulated_query']}")
    print("\n检索结果:")
    for i, doc in enumerate(result2['documents']):
        print(f"  {i+1}. {doc}")

    # 显示对话历史
    print("\n" + "=" * 50)
    print("对话历史")
    print("=" * 50)
    for h in search.get_history():
        print(f"{h['role']}: {h['content']}")
