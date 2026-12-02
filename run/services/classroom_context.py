"""Prepare a verified classroom scene once per durable request, before model execution."""
import json

from knowledge_tree.structure_context import tree_neighborhood
from run.services.elite_ideas_persistence import _atomic_write_json
from run.services.knowledge_questions import _hash
from run.services.learning_db import require_owned_record
from run.services.classroom_personalization import prepare_personalization


def prepare_scene(path, job, context):
    target = path / "classroom_scene.json"
    if target.exists():
        envelope = json.loads(target.read_text(encoding="utf-8"))
        if (envelope.get("version") != 1 or envelope.get("input_sha256") != job["input_sha256"]
                or envelope.get("scene_sha256") != _hash(envelope.get("scene"))):
            raise ValueError("Classroom scene checkpoint damaged; retained")
        return envelope["scene"]
    scene = dict(context)
    owner, map_id = scene.get("user_id"), scene.get("map_id")
    if owner is not None and map_id is not None:
        record = require_owned_record("knowledge-maps", map_id, owner)
        tree = record.get("map_json")
        if not isinstance(tree, dict) or str(tree.get("id") or "") != scene.get("tree_id"):
            raise ValueError("Current tree does not match the owned map")
        neighborhood = tree_neighborhood(tree, scene.get("node_id"))
        node = neighborhood["current"]
        scene.update(node_title=node["title"], node_content=node["content"], topology=neighborhood,
            node_path=[row["title"] for row in neighborhood["ancestors"]] + [node["title"]],
            tree_revision=_hash(tree), topology_status="verified")
    else:
        # Unlinked legacy/local trees remain usable, but never claim a verified full topology.
        scene["topology_status"] = "unlinked"
        scene["tree_revision"] = None
    if owner is not None:
        scene["personalization"] = prepare_personalization(owner).model_dump(mode="json")
    _atomic_write_json(str(target), {"version": 1, "input_sha256": job["input_sha256"],
        "scene_sha256": _hash(scene), "scene": scene})
    return scene
