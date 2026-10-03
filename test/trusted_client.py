"""Business regressions use an explicit isolated service credential.

Authorization attacks are exercised separately by check_authorization.py.
Index routes retain their existing explicit positive and negative credentials.
"""
import os
from fastapi.testclient import TestClient as FastAPITestClient

os.environ["LEARNING_DB_INTERNAL_TOKEN"] = "isolated-business-regression-service"


class TestClient(FastAPITestClient):
    def request(self, method, url, **kwargs):
        if "/knowledge-map-index" not in str(url):
            headers = dict(kwargs.pop("headers", None) or {})
            headers.setdefault("X-Internal-Token", os.environ["LEARNING_DB_INTERNAL_TOKEN"])
            kwargs["headers"] = headers
        return super().request(method, url, **kwargs)
