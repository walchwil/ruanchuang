"""Recoverable account-scoped vector indexes derived from persisted knowledge maps."""
from datetime import datetime
from typing import Any, Dict
import hashlib
import json
import os
from pathlib import Path
import re
import logging

from run.services.learning_db import api_base_url, requests_session_for_url
from run.services.sparky_history import _generation_lock, _archive_lock

def flatten_tree_to_docs(tree: Dict[str, Any]) -> tuple[list[str], list[dict], list[str]]:
    """把 TreeRoot JSON 扁平化为 (documents, metadatas, ids_suffixes)。"""

    if not isinstance(tree, dict):
        raise ValueError("tree 必须是对象")

    root_id = str(tree.get("id", "root")).strip() or "root"
    root_title = str(tree.get("title", "")).strip()

    documents: list[str] = []
    metadatas: list[dict] = []
    id_suffixes: list[str] = []
    ingested_at = datetime.utcnow().isoformat() + "Z"

    def walk(node: Dict[str, Any], path_titles: list[str], depth: int):
        if not isinstance(node, dict):
            return
        node_id = str(node.get("id", "")).strip()
        title = str(node.get("title", "")).strip()
        content = str(node.get("content", "")).strip()
        related = node.get("relatedNodeId")
        related = None if related in ("", "null", "None") else related

        if node_id and title:
            path_str = " > ".join([t for t in path_titles if t])
            doc = f"标题：{title}\n路径：{path_str}\n内容：{content}".strip()
            documents.append(doc)
            metadatas.append(
                {
                    "rootId": root_id,
                    "rootTitle": root_title,
                    "nodeId": node_id,
                    "title": title,
                    "relatedNodeId": related,
                    "path": path_str,
                    "depth": depth,
                    "ingestedAt": ingested_at,
                }
            )
            id_suffixes.append(node_id)

        children = node.get("children") or []
        if isinstance(children, list):
            for ch in children:
                if isinstance(ch, dict):
                    walk(ch, path_titles + [str(ch.get("title", "")).strip()], depth + 1)

    walk(tree, [root_title], 0)
    return documents, metadatas, id_suffixes


class KnowledgeIndexConsumer:
    """Bounded replay and full rolling audit; SQL remains the source of truth."""

    def __init__(self, chroma_path):
        self.chroma_path = Path(chroma_path).resolve()
        self.pending_cursor = (0, 0)
        self.audit_cursor = (0, 0)

    def _request(self, method, path, **kwargs):
        url = api_base_url() + "/knowledge-map-index" + path
        with requests_session_for_url(url) as session:
            response = session.request(method, url,
                headers={"X-Internal-Token": os.environ["LEARNING_DB_INTERNAL_TOKEN"]},
                timeout=(2, 10), **kwargs)
        response.raise_for_status()
        return response.json()

    @staticmethod
    def _validate(job):
        if not isinstance(job, dict) or job.get("protocol_version") != 1:
            raise ValueError("Unsupported index protocol")
        if any(type(job.get(key)) is not int or job[key] <= 0 for key in ("map_id", "user_id")):
            raise ValueError("Invalid index ownership")
        if not re.fullmatch(r"[a-f0-9]{64}", str(job.get("revision") or "")) or type(job.get("deleted")) is not bool:
            raise ValueError("Invalid index revision")

    def reconcile(self, listed_job):
        self._validate(listed_job)
        map_id, user_id = listed_job["map_id"], listed_job["user_id"]
        lock = self.chroma_path / "index_locks" / f"user{user_id}_map{map_id}.json"
        # ponytail: shared-directory process locks; distributed workers need a database lease.
        with _generation_lock(str(lock)), _archive_lock(lock):
            # A worker delayed behind another worker must not write its old listed revision.
            job = self._request("GET", f"/{map_id}", params={"user_id": user_id})
            self._validate(job)
            if (job["map_id"], job["user_id"]) != (map_id, user_id):
                raise ValueError("Index source identity changed")
            documents, metadatas, ids = [], [], []
            if not job["deleted"]:
                tree = job.get("tree")
                revision = hashlib.sha256(json.dumps(tree, ensure_ascii=False, sort_keys=True,
                    separators=(",", ":")).encode()).hexdigest()
                if not isinstance(tree, dict) or revision != job["revision"]:
                    raise ValueError("Invalid or stale index source; retained")
                documents, metadatas, suffixes = flatten_tree_to_docs(tree)
                if not documents or len(set(suffixes)) != len(suffixes):
                    raise ValueError("Missing or duplicate knowledge node IDs; retained")
                ids = [f"user{user_id}:map{map_id}:node:{node_id}" for node_id in suffixes]
                metadatas = [{**{key: value if isinstance(value, (str, int, float, bool)) else str(value) for key, value in meta.items()
                    if value is not None and key != "ingestedAt"}, "userId": user_id,
                    "mapId": map_id, "indexRevision": job["revision"], "source": "knowledge_map"}
                    for meta in metadatas]
            from knowledge_tree.chroma_search import (get_chroma_client,
                get_owned_embedding_function, owned_collection_name)
            client = get_chroma_client(str(self.chroma_path))
            if job["deleted"]:
                from chromadb.errors import NotFoundError
                try:
                    collection = client.get_collection(name=owned_collection_name(), embedding_function=None)
                except NotFoundError:
                    collection = None
            else:
                collection = client.get_or_create_collection(name=owned_collection_name(),
                    embedding_function=get_owned_embedding_function())
            scope = {"$and": [{"userId": user_id}, {"mapId": map_id}]}
            expected = {identity: (doc, meta) for identity, doc, meta in zip(ids, documents, metadatas)}

            def contents():
                result = collection.get(where=scope, include=["documents", "metadatas"])
                return {identity: (doc, meta) for identity, doc, meta in
                    zip(result["ids"], result["documents"], result["metadatas"])}

            changed = []
            if collection is not None:
                current = contents()
                changed = [identity for identity in ids if current.get(identity) != expected[identity]]
                batch_size = client.get_max_batch_size()
                for offset in range(0, len(changed), batch_size):
                    batch = changed[offset:offset + batch_size]
                    collection.upsert(ids=batch, documents=[expected[key][0] for key in batch],
                        metadatas=[expected[key][1] for key in batch])
                obsolete = list(current.keys() - expected.keys())
                for offset in range(0, len(obsolete), batch_size):
                    collection.delete(ids=obsolete[offset:offset + batch_size])
                if contents() != expected:
                    raise RuntimeError("Index verification failed; retained")
            receipt = {key: job[key] for key in ("user_id", "revision", "deleted")}
            acknowledged = self._request("POST", f"/{map_id}/ack", json=receipt)
            if acknowledged != {"protocol_version": 1, "map_id": map_id, **receipt}:
                raise ValueError("Invalid index acknowledgement; retry required")
            return len(changed)

    def run_once(self, limit=10):
        if os.getenv("LEARNING_DB_DISABLE") == "1" or not os.getenv("LEARNING_DB_INTERNAL_TOKEN"):
            return {"processed": 0, "failed": 0, "disabled": True}
        limit = max(1, min(int(limit), 100))
        counts = {"processed": 0, "failed": 0}
        seen = set()
        for audit in (False, True):
            cursor = self.audit_cursor if audit else self.pending_cursor
            jobs = self._request("GET", "/pending", params={"after_id": cursor[0],
                "after_user_id": cursor[1], "limit": limit, "audit": audit})
            if not isinstance(jobs, list) or len(jobs) > limit:
                raise ValueError("Invalid index scan response")
            next_cursor = cursor
            for job in jobs:
                self._validate(job)
                identity = (job["map_id"], job["user_id"])
                if identity <= next_cursor:
                    raise ValueError("Invalid index scan order")
                next_cursor = identity
                if identity in seen:
                    continue
                seen.add(identity)
                try:
                    self.reconcile(job)
                    counts["processed"] += 1
                except Exception as error:
                    counts["failed"] += 1
                    logging.getLogger(__name__).exception("Knowledge index job retained: %s", identity)
            # Rotate past invalid sources too; a single bad legacy map cannot starve the rest.
            next_cursor = next_cursor if len(jobs) == limit else (0, 0)
            if audit:
                self.audit_cursor = next_cursor
            else:
                self.pending_cursor = next_cursor
        return counts

