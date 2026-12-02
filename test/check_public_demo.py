"""Run: .venv/Scripts/python.exe test/check_public_demo.py (no network/cloud calls)."""
import asyncio
import gzip
from pathlib import Path
import sys
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

import httpx
from fastapi import FastAPI
from starlette.applications import Starlette
from starlette.routing import Route

from run.public_demo import proxy, upstream_port
from run.api.open_source import router


async def check():
    assert upstream_port("/api/v1/login") == 8000
    assert upstream_port("/api/v1/photos/a/image") == 8000
    assert upstream_port("/api/v1/qa/ask/") == 8001
    assert upstream_port("/api/v1/documents/add") == 8001
    assert upstream_port("/elite_ideas/images/a.png") == 8001
    assert upstream_port("/opensource/projects") == 8001
    compressed = gzip.compress(b"image-or-pdf-contents" * 100)
    calls = []

    async def local(request):
        calls.append(request)
        assert "x-internal-token" not in request.headers
        assert "x-forwarded-host" not in request.headers
        assert "x-remove-me" not in request.headers
        assert request.headers["authorization"] == "Bearer demo-token"
        if request.url.path.endswith("/login"):
            assert request.url.port == 8000
            assert await request.aread() == b'{"email":"demo"}'
            return httpx.Response(201, stream=httpx.ByteStream(b'{"code":200}'), headers={"x-receipt": "kept"})
        if request.url.path == "/redirect":
            return httpx.Response(307, stream=httpx.ByteStream(b""), headers={"location": "http://127.0.0.1:8001/chat/?page=2"})
        assert request.url.port == 8001
        assert request.url.query == b"filename=a%2Fb&user_id=9"
        return httpx.Response(200, stream=httpx.ByteStream(compressed), headers={"content-encoding": "gzip",
            "content-length": str(len(compressed)), "content-type": "application/octet-stream"})

    app = Starlette(routes=[Route("/{path:path}", proxy, methods=["GET", "POST"])])
    async with httpx.AsyncClient(transport=httpx.MockTransport(local)) as backend:
        app.state.client = backend
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="https://demo.example",
            headers={"Authorization": "Bearer demo-token", "X-Internal-Token": "must-not-forward",
                     "X-Forwarded-Host": "attacker", "Connection": "X-Remove-Me", "X-Remove-Me": "bad"}) as client:
            response = await client.post("/api/v1/login", content=b'{"email":"demo"}')
            assert response.status_code == 201 and response.headers["x-receipt"] == "kept"
            response = await client.get("/elite_ideas/images/a.png?filename=a%2Fb&user_id=9")
            assert response.content == gzip.decompress(compressed)
            response = await client.get("/redirect")
            assert response.status_code == 307 and response.headers["location"] == "/chat/?page=2"
            assert (await client.get("/docs")).status_code == 404
            assert (await client.get("/_demo/health")).json() == {"status": "ok"}
    assert len(calls) == 3

    def github(request):
        assert request.url.params["q"] == "ai language:python"
        assert request.url.params["page"] == "2"
        return httpx.Response(200, json={"total_count": 12, "items": [{"name": "demo", "html_url": "https://github.com/a/demo",
            "owner": {"login": "a", "avatar_url": "https://avatars.example/a"}, "description": None,
            "language": "Python", "stargazers_count": 123, "forks_count": 4}]})

    app = FastAPI()
    app.include_router(router)
    real_client = httpx.AsyncClient
    async with real_client(transport=httpx.ASGITransport(app=app), base_url="http://local") as client:
        with patch("run.api.open_source.httpx.AsyncClient", side_effect=lambda **kw: real_client(transport=httpx.MockTransport(github), **kw)):
            response = await client.get("/opensource/projects?keyword=ai&pageNum=2&pageSize=10")
            assert response.status_code == 200
            project = response.json()["data"]["projects"][0]
            assert project["title"] == "demo" and project["stars"] == "123" and project["description"] == ""
            assert (await client.get("/opensource/projects?keyword=ai&pageSize=101")).status_code == 422
    print("PASS: routing, auth/header boundary, request body, compressed streaming, redirects, GitHub mobile contract")


if __name__ == "__main__":
    asyncio.run(check())
