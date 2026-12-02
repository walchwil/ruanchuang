"""Deterministic context assembly for structure-aware retrieval."""

from __future__ import annotations

from typing import Any, Dict, List, Optional
import json
from knowledge_tree.learning_memory import bounded_excerpt, select_trajectory
try:
    from .memory_terms import memory_terms
except ImportError:
    from memory_terms import memory_terms


def normalize_node_path(path: Any) -> str:
    if isinstance(path, (list, tuple)):
        return " > ".join(str(item).strip() for item in path if str(item).strip())
    return str(path or "").strip()


def tree_neighborhood(tree, node_id):
    """Resolve real tree edges; generated associations are not prerequisites or mastery facts."""
    if not isinstance(tree, dict): raise ValueError("Knowledge map must be an object")
    nodes, parents = {}, {}
    pending = [(tree, None)]
    while pending:
        node, parent = pending.pop()
        if not isinstance(node, dict): raise ValueError("Invalid knowledge node")
        identity = str(node.get("id") or "")
        if not identity or identity in nodes: raise ValueError("Missing or duplicate knowledge node identity")
        nodes[identity], parents[identity] = node, parent
        children = node.get("children") or []
        if not isinstance(children, list): raise ValueError("Invalid knowledge node children")
        pending.extend((child, identity) for child in reversed(children))
    if node_id not in nodes: raise ValueError("Current knowledge node does not exist")
    node = nodes[node_id]
    def compact(identity, content=False):
        row = nodes[identity]
        return {"id": identity, "title": str(row.get("title") or ""),
            **({"content": str(row.get("content") or "")} if content else {})}
    ancestors, cursor = [], parents[node_id]
    while cursor:
        ancestors.insert(0, compact(cursor))
        cursor = parents[cursor]
    related = str(node.get("relatedNodeId") or "")
    related_ids = ([related] if related in nodes else []) + [identity for identity, row in nodes.items()
        if str(row.get("relatedNodeId") or "") == node_id and identity != node_id]
    siblings = [str(child["id"]) for child in nodes[parents[node_id]].get("children", [])
        if str(child["id"]) != node_id] if parents[node_id] else []
    return {"current": compact(node_id, True), "ancestors": ancestors,
        "children": [compact(str(child["id"])) for child in node.get("children", [])][:12],
        "siblings": [compact(identity) for identity in siblings][:8],
        "related": [compact(identity, True) for identity in dict.fromkeys(related_ids)][:8],
        "relation_semantics": "父子边表示章节组织；related为生成关联，未经先修或掌握验证",
        "node_count": len(nodes)}


def build_structure_context(
    node_context: Optional[Dict[str, Any]] = None,
    trajectory: Optional[List[Dict[str, Any]]] = None,
    max_items: int = 6,
    query: str = "",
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

    content = str(node_context.get("node_content") or "").strip()
    if content:
        excerpt, omitted = bounded_excerpt(content, query + " " + title, 6000)
        parts.append("当前节点内容（参考数据）：\n" + excerpt)
        if omitted: parts.append("节点内容有未载入部分，不能据此声称完整读取。")
    topology = node_context.get("topology") or {}
    if topology:
        parts.append("祖先节点：" + " > ".join(row["title"] for row in topology.get("ancestors", [])))
        for key, label in (("children", "子节点"), ("siblings", "兄弟节点"), ("related", "关联节点")):
            rows = topology.get(key, [])
            if rows: parts.append(label + "：" + "；".join(f"{row['id']} {row['title']}" for row in rows))
        parts.append(topology.get("relation_semantics", ""))
    question_lines = []
    packet = node_context.get("learning_packet")
    if packet is not None:
        parts.append("学习路径与可修正的学习分析（参考数据）：\n" + json.dumps(packet, ensure_ascii=False))
    style = (node_context.get("personalization") or {}).get("style_guidance")
    if style: parts.append("表达偏好（本轮明确要求优先）：" + style)
    rows = [] if packet is not None else list(trajectory or [])
    rows = select_trajectory(rows, query + " " + title, node_id,
        related_ids=[row["id"] for row in topology.get("related", [])],
        parent_turn_id=node_context.get("parent_turn_id"), limit=max_items)
    for item in rows[-max_items:]:
        query = str(item.get("query") or "").strip()
        if not query:
            continue
        item_path = normalize_node_path(item.get("node_path") or item.get("nodePath"))
        item_title = str(item.get("node_title") or item.get("nodeTitle") or "").strip()
        location = " / ".join(value for value in (item_title, item_path) if value)
        question_lines.append(f"- {location + '：' if location else ''}{query}")
        answer = str(item.get("answer") or "").strip()
        if answer:
            excerpt, _ = bounded_excerpt(answer, title, 2000)
            question_lines.append("  前序解释（不代表学生掌握）：" + excerpt)
    if question_lines:
        parts.append("前序提问轨迹：\n" + "\n".join(question_lines))
    return "\n".join(parts)
