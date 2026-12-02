"""Internal learning search: BM25 + semantic recall, RRF, parent expansion, optional rerank.

The corpus is refreshed from owned current SQL records once per agent run. Cached
vectors are content-addressed; stale/deleted documents never become search hits.
"""
from __future__ import annotations

from collections import defaultdict
from contextlib import closing
from datetime import datetime, timezone
import json
import os
from pathlib import Path
import re
import sqlite3
import threading
import time
from zoneinfo import ZoneInfo

import numpy as np
from rank_bm25 import BM25Plus

from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_protocol import digest


def terms(text):
    """Preserve Latin/formula terms and all Chinese bigrams, rather than the old 16-term cap."""
    parts = re.findall(r"[a-zA-Z0-9_]+|[\u4e00-\u9fff]+", text.lower())
    return [token for part in parts for token in
        ([part] if not re.fullmatch(r"[\u4e00-\u9fff]+", part) or len(part) < 2
         else [part[i:i + 2] for i in range(len(part) - 1)])]


def split_text(text, size=900, overlap=160):
    """Index the entire text; prefer paragraph/sentence boundaries and overlap context."""
    start = 0
    while start < len(text):
        end = min(start + size, len(text))
        if end < len(text):
            boundary = max(text.rfind("\n", start + size // 2, end), text.rfind("。", start + size // 2, end))
            if boundary > start: end = boundary + 1
        yield start, end, text[start:end]
        if end == len(text): break
        start = max(start + 1, end - overlap)


def validate_source(row):
    if (not isinstance(row, dict) or row.get("kind") not in {"brief", "elite"}
        or not isinstance(row.get("source_id"), str) or not row["source_id"]
        or not isinstance(row.get("text"), str) or not isinstance(row.get("revision"), str)):
        raise ValueError("Invalid classroom source protocol")
    if row.get("target_date") is not None:
        datetime.strptime(row["target_date"], "%Y-%m-%d")
    return row


class LearningSources:
    def __init__(self, owner, root, *, session_factory=requests_session_for_url,
                 local_sources=(), deadline=None, max_sources=10000):
        self.owner, self.root = owner, Path(root)
        self.session_factory, self.deadline = session_factory, deadline
        self.max_sources = max_sources
        self.local_sources = list(local_sources)
        self.corpus = None
        self.unavailable = []

    def _pages(self, kind, day=None):
        base = api_base_url()
        params = {"user_id": self.owner, "kind": kind, "limit": 100,
            "timezone_name": os.getenv("SPARKY_CALENDAR_TIMEZONE", "Asia/Shanghai")}
        if day: params["target_date"] = day
        with self.session_factory(base) as session:
            for _ in range(self.max_sources // 100 + 2):
                left = self.deadline - time.monotonic() if self.deadline else 10
                if left <= 0: raise TimeoutError("Classroom source read budget exhausted")
                response = session.get(base + "/sparky/sources", params=params, timeout=(0.5, min(8, left)))
                response.raise_for_status()
                page = response.json()
                if (page.get("version") != 1 or page.get("user_id") != self.owner
                    or not isinstance(page.get("items"), list) or len(page["items"]) > 100
                    or type(page.get("has_more")) is not bool):
                    raise ValueError("Classroom source account or protocol differs")
                yield [validate_source(row) for row in page["items"]]
                if not page["has_more"]: return
                cursor = page.get("next_cursor")
                if not isinstance(cursor, str) or not cursor or cursor == params.get("after_id"):
                    raise ValueError("Classroom source cursor did not advance")
                params["after_id"] = cursor
        raise ValueError("Classroom source enumeration exceeded budget")

    def selected_extras(self, day):
        if os.getenv("LEARNING_DB_DISABLE") == "1":
            return self._local_elites(day)
        rows = []
        for kind in ("elite", "recap"):
            rows.extend(row for page in self._pages(kind, day) for row in page)
        return rows

    def _local_elites(self, day=None):
        rows = []
        zone = ZoneInfo(os.getenv("SPARKY_CALENDAR_TIMEZONE", "Asia/Shanghai"))
        for path in (self.root / "data/elite_ideas").glob(f"user{self.owner}_*_elite_ideas_db.json"):
            payload = json.loads(path.read_text(encoding="utf-8"))
            if payload.get("user_id") != self.owner: continue
            for index, card in enumerate(payload.get("elite_idea_cards", [])[:2]):
                stamp = card.get("created_at") or card.get("create_at") or payload.get("created_at")
                try:
                    moment = datetime.fromisoformat(str(stamp).replace("Z", "+00:00"))
                    if moment.tzinfo is None: moment = moment.replace(tzinfo=zone)
                    target = moment.astimezone(zone).date().isoformat()
                except (ValueError, TypeError): continue
                if day and target != day: continue
                title = str(card.get("meta_idea_name") or card.get("title") or "")
                text = str(card.get("meta_explanation") or card.get("description") or "")
                identity = "elite:" + str(card.get("snapshot_id") or digest([path.name, index]))
                rows.append({"source_id": identity, "kind": "elite", "target_date": target,
                    "title": title, "text": text, "revision": digest([title, text]),
                    "payload": {"title": title, "description": text}})
        return rows

    def all(self):
        if self.corpus is not None: return self.corpus
        rows = []
        if os.getenv("LEARNING_DB_DISABLE") == "1":
            rows.extend(self.local_sources)
            rows.extend(self._local_elites())
            for path in (self.root / "data/daily_briefs").glob(f"brief_*_user{self.owner}*.json"):
                payload = json.loads(path.read_text(encoding="utf-8"))
                if payload.get("user_id") != self.owner: continue
                day = payload.get("target_date")
                if not day: continue
                text = str(payload.get("posterior_insight") or "") + "\n" + str(payload.get("key_concepts") or "")
                rows.append({"source_id": "local-brief:" + path.name, "kind": "brief", "target_date": day,
                    "title": str(payload.get("source_handouts") or "每日简报"), "text": text,
                    "revision": digest(payload), "payload": payload})
        else:
            for kind in ("brief", "elite", "recap"):
                rows.extend(row for page in self._pages(kind) for row in page)
                if len(rows) > self.max_sources: raise ValueError("Classroom corpus exceeds source budget")
            # Retain only unacknowledged local inputs, not an obsolete copy of a SQL row.
            rows.extend(row for row in self.local_sources if row["source_id"].startswith("local-brief:"))
        self.corpus = list({row["source_id"]: validate_source(row) for row in rows}.values())
        return self.corpus

    def read_details(self, source, focus):
        """Optional Elite case TEXT only. Never download PDFs or transfer base64 images."""
        if source["kind"] != "elite" or os.getenv("LEARNING_DB_DISABLE") == "1": return source
        identity = source["source_id"].removeprefix("elite:")
        if not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", identity): return source
        base = api_base_url()
        left = self.deadline - time.monotonic() if self.deadline else 8
        if left <= 0: raise TimeoutError("Source detail budget exhausted")
        with self.session_factory(base) as session:
            response = session.get(base + "/elite-ideas/" + identity,
                params={"user_id": self.owner}, timeout=(0.5, min(8, left)))
        response.raise_for_status()
        row = response.json()
        if row.get("user_id") != self.owner or row.get("id") != identity:
            raise ValueError("Elite detail account differs")
        cases = [{"title": str(case.get("title") or ""), "description": str(case.get("description") or "")}
            for case in row.get("instances", []) if isinstance(case, dict)]
        text = str(row.get("description") or "")
        if cases:
            ranked = sorted(cases, key=lambda c: sum(term in (c["title"] + c["description"]).lower()
                for term in set(terms(focus))), reverse=True)
            text += "\n案例（辅助理解）：\n" + "\n".join(c["title"] + "\n" + c["description"] for c in ranked[:2])
        return {**source, "title": row["title"], "text": text,
            "detail_revision": digest(cases), "details_loaded": True}


_model_lock = threading.RLock()
_encoders = {}
_rerankers = {}
_prewarm_status = "not_started"


def semantic_encoder():
    """Reuse the project's real Chinese encoder; hash test mode is explicitly disallowed here."""
    if os.getenv("KNOWLEDGE_TREE_EMBEDDING_MODE", "").lower() == "hash":
        raise RuntimeError("Hash vectors are not Sparky semantic retrieval")
    model = os.getenv("SPARKY_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5")
    from knowledge_tree.chroma_search import embedding_device
    from sentence_transformers import SentenceTransformer
    key = (model, embedding_device())
    with _model_lock:
        if key not in _encoders:
            # Preparation happens off the request path; no network downloads while a student waits.
            _encoders[key] = SentenceTransformer(model, device=key[1], local_files_only=True)
        return _encoders[key], "sentence-transformer:" + model


def rerank_pairs(query, texts):
    model = os.getenv("SPARKY_RERANK_MODEL", "").strip()
    if not model: return None
    from knowledge_tree.chroma_search import embedding_device
    from sentence_transformers import CrossEncoder
    key = (model, embedding_device())
    with _model_lock:
        if key not in _rerankers:
            _rerankers[key] = CrossEncoder(model, device=key[1], local_files_only=True)
        return _rerankers[key].predict([(query, text) for text in texts], batch_size=16).tolist()


def prewarm_search():
    """Load locally prepared weights at startup, without indexing private corpora or downloading."""
    global _prewarm_status
    _prewarm_status = "warming"
    try:
        encoder, _ = semantic_encoder()
        encoder.encode(["门控让信息选择性通过"], normalize_embeddings=True, show_progress_bar=False)
        if os.getenv("SPARKY_RERANK_MODEL", "").strip():
            rerank_pairs("门控思想", ["LSTM的门调节信息流"])
        _prewarm_status = "ready"
    except Exception:
        _prewarm_status = "degraded"
    return search_health()


def search_health():
    return {"prewarm_status": _prewarm_status, "semantic_loaded": bool(_encoders),
        "embedding_model": os.getenv("SPARKY_EMBEDDING_MODEL", "BAAI/bge-small-zh-v1.5"),
        "reranker_configured": bool(os.getenv("SPARKY_RERANK_MODEL", "").strip()),
        "reranker_loaded": bool(_rerankers), "downloads_on_request": False,
        "fallback": "BM25; search result explicitly reports missing semantic/rerank components"}


class HybridSearch:
    def __init__(self, sources, owner, cache_root, *, encoder=None, reranker=None, semantic=True, deadline=None):
        self.sources = {row["source_id"]: validate_source(row) for row in sources}
        self.owner, self.cache_root = owner, Path(cache_root)
        self.encoder, self.reranker, self.semantic = encoder, reranker, semantic
        self.deadline = deadline
        self.chunks = []
        for row in self.sources.values():
            self._check_time()
            for start, end, text in split_text(row["text"]):
                if len(self.chunks) >= 50000: raise TimeoutError("Search chunk budget exhausted")
                self.chunks.append({"source_id": row["source_id"], "start": start, "end": end,
                    "text": row["title"] + "\n" + text, "key": digest([row["source_id"], row["revision"], start, text])})
        tokenized = [terms(chunk["text"]) or ["__empty__"] for chunk in self.chunks]
        self.bm25 = BM25Plus(tokenized) if tokenized else None
        self.vectors = None
        self.unavailable = []
        self.vector_cache_hits = 0

    def _check_time(self):
        if self.deadline is not None and time.monotonic() >= self.deadline:
            raise TimeoutError("Search time budget exhausted")

    def _vectors(self):
        self._check_time()
        if self.vectors is not None: return
        if self.encoder is None:
            self.encoder, space = semantic_encoder()
        else:
            space = str(getattr(self.encoder, "cache_key", type(self.encoder).__name__))
        self.cache_root.mkdir(parents=True, exist_ok=True)
        with closing(sqlite3.connect(self.cache_root / f"user{self.owner}_vectors.sqlite", timeout=2)) as db:
            db.execute("CREATE TABLE IF NOT EXISTS vectors (space TEXT, key TEXT, vector BLOB, PRIMARY KEY(space,key))")
            found = dict(db.execute("SELECT key, vector FROM vectors WHERE space=?", (space,)).fetchall())
            vectors, pending = {}, []
            for chunk in self.chunks:
                if chunk["key"] in found:
                    vectors[chunk["key"]] = np.frombuffer(found[chunk["key"]], dtype=np.float32)
                    self.vector_cache_hits += 1
                else: pending.append(chunk)
            for offset in range(0, len(pending), 32):
                self._check_time()
                batch = pending[offset:offset + 32]
                values = np.asarray(self.encoder.encode([c["text"] for c in batch],
                    normalize_embeddings=True, show_progress_bar=False), dtype=np.float32)
                if len(values) != len(batch) or values.ndim != 2 or not np.isfinite(values).all():
                    raise ValueError("Invalid semantic embeddings")
                for chunk, vector in zip(batch, values):
                    vectors[chunk["key"]] = vector
                    db.execute("INSERT OR REPLACE INTO vectors VALUES (?,?,?)", (space, chunk["key"], vector.tobytes()))
            self.vectors = np.stack([vectors[c["key"]] for c in self.chunks])
            # Cached data is derived and can be rebuilt. Remove obsolete revisions for this account.
            active = {c["key"] for c in self.chunks}
            db.executemany("DELETE FROM vectors WHERE space=? AND key=?", [(space, k) for k in found if k not in active])
            db.commit()

    def search(self, queries, *, limit=6, exclude_ids=(), date_scope=None, max_chars=14000):
        started = time.perf_counter()
        queries = list(dict.fromkeys(q.strip() for q in queries if q.strip()))[:3]
        eligible = {i for i, chunk in enumerate(self.chunks)
            if chunk["source_id"] not in exclude_ids and
                (date_scope is None or self.sources[chunk["source_id"]]["target_date"] == date_scope)}
        fused = defaultdict(float)
        if not eligible or not queries:
            return {"items": [], "unavailable": [], "latency_ms": 0, "corpus_size": len(self.sources)}
        vectors_ready = False
        if self.semantic:
            try:
                self._vectors()
                vectors_ready = True
            except Exception:
                self.unavailable = list(dict.fromkeys(self.unavailable + ["semantic_retrieval"]))
        for query in queries:
            self._check_time()
            query_terms = terms(query)
            lexical = self.bm25.get_scores(query_terms)
            # BM25Plus includes a baseline; require an actual lexical match for this list.
            matched = [i for i in eligible if set(query_terms).intersection(terms(self.chunks[i]["text"]))]
            lists = [sorted(matched, key=lambda i: (-float(lexical[i]), i))[:24]]
            if vectors_ready:
                try:
                    q = "为这个句子生成表示以用于检索相关文章：" + query
                    vector = np.asarray(self.encoder.encode([q], normalize_embeddings=True, show_progress_bar=False), dtype=np.float32)[0]
                    similarities = self.vectors @ vector
                    lists.append(sorted(eligible, key=lambda i: (-float(similarities[i]), i))[:24])
                except Exception:
                    self.unavailable = list(dict.fromkeys(self.unavailable + ["semantic_query"]))
            for ranking in lists:
                for rank, index in enumerate(ranking, 1): fused[index] += 1 / (60 + rank)
        best = {}
        for index in sorted(fused, key=lambda i: (-fused[i], i)):
            identity = self.chunks[index]["source_id"]
            if identity not in best: best[identity] = index
        shortlisted = list(best.values())[:24]
        reranked = False
        if shortlisted:
            try:
                fn = self.reranker or rerank_pairs
                values = fn("；".join(queries), [self.chunks[i]["text"] for i in shortlisted])
                if values is not None:
                    if len(values) != len(shortlisted) or not np.isfinite(values).all(): raise ValueError("Invalid rerank scores")
                    shortlisted = [i for _, i in sorted(zip(values, shortlisted), key=lambda pair: (-float(pair[0]), pair[1]))]
                    reranked = True
            except Exception:
                self.unavailable = list(dict.fromkeys(self.unavailable + ["reranker"]))
        # Main classroom material gets priority; Elite Ideas supplement it.
        brief_hits = [i for i in shortlisted if self.sources[self.chunks[i]["source_id"]]["kind"] == "brief"]
        chosen = brief_hits[:min(3, limit)]
        chosen.extend(i for i in shortlisted if i not in chosen)
        items, used = [], 0
        for index in chosen[:limit]:
            chunk = self.chunks[index]
            row = self.sources[chunk["source_id"]]
            lo, hi = max(0, chunk["start"] - 350), min(len(row["text"]), chunk["end"] + 700)
            text = row["text"][lo:hi]
            if used + len(text) > max_chars: continue
            used += len(text)
            items.append({**row, "text": text, "payload": {}, "excerpted": lo > 0 or hi < len(row["text"]),
                "window": [lo, hi], "rrf_score": fused[index]})
        return {"items": items, "unavailable": self.unavailable.copy(),
            "latency_ms": round((time.perf_counter() - started) * 1000, 2),
            "corpus_size": len(self.sources), "chunk_count": len(self.chunks),
            "semantic_used": vectors_ready, "rerank_used": reranked,
            "vector_cache_hits": self.vector_cache_hits, "candidate_count": len(best),
            "queries": queries}
