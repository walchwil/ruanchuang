"""Actual recommendation selection/HTTP shape and account boundaries; no inference."""
import ast
import asyncio
from contextlib import closing
from datetime import datetime, timezone
import glob
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))
from fastapi import FastAPI, HTTPException
from fastapi.testclient import TestClient
from jose import jwt
from DB.auth import secure_routes
from skill.ebbinghaus_recommender import recommend_ebbinghaus_brief
from skill.briefing_storage import to_minimal_daily_brief_response
from run.services.brief_inputs import owned_brief_pages
from run.services.sparky_history import owned_link_pages, owned_link_payload, link_presentation_receipt


def attach_recommendations(app, directory):
    names = {"_read_owned_brief", "_scan_daily_brief_files_for_user", "_build_user_history_from_daily_briefs", "_recommendation_payload", "recommend_content_get"}
    parsed = ast.parse((ROOT / "run/api/recommendations.py").read_text(encoding="utf-8"))
    selected = [node for node in parsed.body if getattr(node, "name", None) in names]
    if {node.name for node in selected} != names: raise RuntimeError("Recommendation route inventory changed")
    namespace = dict(router=app, project_root=str(directory), os=os, glob=glob, json=json, asyncio=asyncio,
        datetime=datetime, timezone=timezone, closing=closing, owned_brief_pages=owned_brief_pages,
        owned_link_pages=owned_link_pages, owned_link_payload=owned_link_payload, link_presentation_receipt=link_presentation_receipt,
        HTTPException=HTTPException, recommend_ebbinghaus_brief=recommend_ebbinghaus_brief,
        to_minimal_daily_brief_response=to_minimal_daily_brief_response)
    exec(compile(ast.Module(body=selected, type_ignores=[]), str(ROOT / "run/api/recommendations.py"), "exec"), namespace)
    return namespace


class RecommendationCheck(unittest.TestCase):
    def setUp(self):
        self.temporary = tempfile.TemporaryDirectory(prefix="recommendations-", dir=ROOT / "data/test")
        self.addCleanup(self.temporary.cleanup)
        self.directory = Path(self.temporary.name)
        self.briefs = self.directory / "data/daily_briefs"
        self.briefs.mkdir(parents=True)
        self.app = FastAPI()
        self.namespace = attach_recommendations(self.app, self.directory)
        self.key = "isolated-recommendations-test-signing-key"
        environment = patch.dict(os.environ, {"JWT_SECRET_KEY": self.key, "LEARNING_DB_DISABLE": "1"})
        environment.start()
        self.addCleanup(environment.stop)
        secure_routes(self.app, gateway=True)
        self.client = TestClient(self.app)
        self.addCleanup(self.client.close)

    def write(self, name, owner, text, when):
        path = self.briefs / name
        path.write_text(json.dumps(dict(user_id=owner, posterior_insight=text, key_concepts=text,
            prompt_questions=[text + " question"])), encoding="utf-8")
        os.utime(path, (when, when))
        return path

    def headers(self, owner):
        return {"Authorization": "Bearer " + jwt.encode({"sub": f"recommendation-{owner}@test", "user_id": owner,
            "exp": 4102444800}, self.key, algorithm="HS256")}

    def test_filename_cannot_claim_foreign_unknown_or_boolean_owner(self):
        self.write("brief_owned_user1.json", 1, "owned", 1000)
        self.write("brief_foreign_user1.json", 2, "foreign", 10)
        self.write("brief_unknown_user1.json", None, "unknown", 10)
        self.write("brief_boolean_user1.json", True, "boolean", 10)
        broken = self.briefs / "brief_broken_user1.json"
        broken.write_text("{broken", encoding="utf-8")
        response = self.client.get("/recommend", headers=self.headers(1))
        self.assertEqual(response.status_code, 200)
        self.assertEqual(response.json()["key_concepts"], "owned")
        self.assertEqual(len(self.namespace["_scan_daily_brief_files_for_user"](user_id=1)), 1)
        self.assertEqual(len(list(self.briefs.iterdir())), 5)

    def test_actual_ranking_shapes_and_jwt_scope_remain_compatible(self):
        self.write("brief_recent_user1.json", 1, "recent", 1_900_000_000)
        self.write("brief_old_user1.json", 1, "old", 1_899_000_000)
        self.write("brief_other_user2.json", 2, "other account", 1_899_000_000)
        with patch("skill.ebbinghaus_recommender.time.time", return_value=1_900_000_100):
            one = self.client.get("/recommend?user_id=1&limit=1", headers=self.headers(1))
            two = self.client.get("/recommend?user_id=1&limit=2", headers=self.headers(1))
        self.assertEqual(one.json()["key_concepts"], "old")
        self.assertEqual([row["key_concepts"] for row in two.json()], ["old", "recent"])
        self.assertEqual(one.json()["prompt_questions"], ["old question"])
        self.assertNotIn("updated_at", one.json())
        self.assertEqual(self.client.get("/recommend", headers=self.headers(2)).json()["key_concepts"], "other account")
        self.assertEqual(self.client.get("/recommend?user_id=1", headers=self.headers(2)).status_code, 403)
        self.assertEqual(self.client.get("/recommend").status_code, 401)

    def test_selected_file_is_reverified_after_history_scan(self):
        path = self.write("brief_changed_user1.json", 2, "foreign", 1000)
        self.namespace["_build_user_history_from_daily_briefs"] = lambda **kwargs: ([{"brief_id": 0, "last_view_time": 1000}], 1,
            [{"path": str(path), "remote": None, "viewed_at": 1000}])
        result = self.client.get("/recommend", headers=self.headers(1))
        self.assertEqual(result.status_code, 200)
        self.assertNotIn("foreign", result.text)
        self.assertTrue(path.exists())


if __name__ == "__main__": unittest.main()
