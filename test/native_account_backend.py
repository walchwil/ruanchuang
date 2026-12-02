"""Isolated real Learning_DB for Android recovery acceptance; never a business database."""
import os
from pathlib import Path
import sys

ROOT = Path(__file__).resolve().parents[1]
directory = Path(sys.argv[1]).resolve()
if directory.drive.upper() != "D:" or not directory.is_relative_to((ROOT / "data/test").resolve()):
    raise RuntimeError("Native test database must stay under D: project test storage")
if (directory / "learning.db").exists():
    raise RuntimeError("Use a fresh isolated fixture directory for every acceptance run")
directory.mkdir(parents=True, exist_ok=True)
os.environ.update(DATABASE_URL="sqlite:///" + (directory / "learning.db").as_posix(),
    JWT_SECRET_KEY="native-acceptance-only-jwt-signing-key-no-business-accounts",
    LEARNING_DB_INTERNAL_TOKEN="native-acceptance-only-service-key", DB_STARTUP_MAX_RETRIES="1")
sys.path[:0] = [str(ROOT / "Learning_DB-master"), str(ROOT)]
from main import app
from database import SessionLocal, UserInformation
from utils import get_password_hash
from fastapi.responses import JSONResponse
import uvicorn


@app.on_event("startup")
async def seed_test_accounts():
    with SessionLocal() as db:
        for owner in (1, 2):
            if db.get(UserInformation, owner) is None:
                db.add(UserInformation(id=owner, email=f"native-{owner}@test", name=f"native-{owner}",
                    password=get_password_hash("Native-acceptance-only-2026")))
        db.commit()
        if len(sys.argv) > 2 and sys.argv[2] == "classroom":
            from database import EliteIdeaSnapshot
            from datetime import datetime
            for owner in (1, 2):
                db.add(EliteIdeaSnapshot(id=f"native-memory-{owner}", user_id=owner, created_at=datetime(2025, 1, 1),
                    title="贝叶斯与知识更新", category="概率", description=f"Owned long-term elite memory for account {owner}", instances=[]))
            db.commit()


@app.middleware("http")
async def lose_committed_receipt(request, call_next):
    response = await call_next(request)
    if request.headers.get("X-Native-Lose-Receipt") == "1" and request.method == "POST" and \
        request.url.path in {"/api/v1/knowledge-cards/create", "/api/v1/knowledge-maps", "/api/v1/elite-ideas"} and response.status_code == 200:
        # Complete the real SQL transaction/response, then simulate an unavailable acknowledgement.
        async for _ in response.body_iterator: pass
        return JSONResponse({"detail": "Isolated test lost a committed receipt"}, status_code=503)
    return response


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=18000, access_log=False, log_level="warning")
