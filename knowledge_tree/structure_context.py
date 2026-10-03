"""Deterministic context assembly for structure-aware retrieval."""

from __future__ import annotations

from typing import Any, Dict, List, Optional


def normalize_node_path(path: Any) -> str:
    if isinstance(path, (list, tuple)):
        return " > ".join(str(item).strip() for item in path if str(item).strip())
    return str(path or "").strip()


def build_structure_context(
    node_context: Optional[Dict[str, Any]] = None,
    trajectory: Optional[List[Dict[str, Any]]] = None,
    max_items: int = 6,
) -> str:
    """Build a bounded context string for retrieval and prompting."""
    node_context = node_context or {}
    parts: List[str] = []
    node_id = str(node_context.get("node_id") or node_context.get("nodeId") or "").strip()
    title = str(node_context.get("title") or node_context.get("node_title") or node_context.get("nodeTitle") or "").strip()
    path = normalize_node_path(
        node_context.get("path") or node_context.get("node_path") or node_context.get("nodePath")
    )
    tree_id = str(node_context.get("tree_id") or node_context.get("treeId") or "").strip()
    if tree_id:
        parts.append(f"知识树：{tree_id}")
    if node_id or title or path:
        parts.append(
            f"当前节点：{title or node_id}\n"
            f"节点ID：{node_id or '未知'}\n"
            f"节点路径：{path or '未知'}"
        )

    question_lines = []
    for item in (trajectory or [])[-max_items:]:
        query = str(item.get("query") or "").strip()
        if not query:
            continue
        item_path = normalize_node_path(item.get("node_path") or item.get("nodePath"))
        item_title = str(item.get("node_title") or item.get("nodeTitle") or "").strip()
        location = " / ".join(value for value in (item_title, item_path) if value)
        question_lines.append(f"- {location + '：' if location else ''}{query[:300]}")
    if question_lines:
        parts.append("前序提问轨迹：\n" + "\n".join(question_lines))
    return "\n".join(parts)[:4000]
