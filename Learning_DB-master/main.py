import asyncio
import os

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from sqlalchemy import text
from sqlalchemy.exc import OperationalError

from routers import api_router
from knowledge_card_api import router as knowledge_card_router
from elite_idea_api import router as elite_idea_router
from sparky_link_api import router as sparky_link_router
from photo_api import router as photo_router
from knowledge_index_api import router as knowledge_index_router
from classroom_memory_api import router as classroom_memory_router
from classroom_profile_api import router as classroom_profile_router
from sparky_sources_api import router as sparky_sources_router
from sparky_discovery_api import router as sparky_discovery_router
from database import engine, Base, ensure_schema_compatibility, ensure_legacy_parent_indexes

app = FastAPI(
    title="Learning Management System API",
    description="A comprehensive learning management system API for educational platform",
    version="1.0.0"
)


@app.on_event("startup")
async def _startup_init_db() -> None:
    """等待 DB 就绪后再建表，避免 docker compose 启动顺序导致的连接拒绝。"""

    max_retries = int(os.getenv("DB_STARTUP_MAX_RETRIES", "30"))
    delay_seconds = float(os.getenv("DB_STARTUP_RETRY_SECONDS", "2"))

    last_exc: Exception | None = None
    for _ in range(max_retries):
        try:
            with engine.connect() as conn:
                conn.execute(text("SELECT 1"))
            ensure_legacy_parent_indexes()
            Base.metadata.create_all(bind=engine)
            ensure_schema_compatibility()
            return
        except OperationalError as e:
            code = getattr(e.orig, "args", [None])[0]
            if engine.dialect.name == "mysql" and code not in {2002, 2003, 2006, 2013}:
                raise RuntimeError("Database schema initialization failed; check migration compatibility") from e
            last_exc = e
            await asyncio.sleep(delay_seconds)
        except Exception as e:
            raise RuntimeError(f"Database schema initialization failed: {e}") from e

    # 重试耗尽仍失败，让容器直接退出（compose 会重启），方便尽快暴露问题
    raise RuntimeError(f"Database not ready after retries: {last_exc}")

# 配置CORS中间件
app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],  # 在生产环境中应限制为特定域名
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# 注册API路由器
app.include_router(api_router, prefix="/api/v1")
app.include_router(knowledge_card_router, prefix="/api/v1")
app.include_router(elite_idea_router, prefix="/api/v1")
app.include_router(sparky_link_router, prefix="/api/v1")
app.include_router(photo_router, prefix="/api/v1")
app.include_router(knowledge_index_router, prefix="/api/v1")
app.include_router(classroom_memory_router, prefix="/api/v1")
app.include_router(classroom_profile_router, prefix="/api/v1")
app.include_router(sparky_sources_router, prefix="/api/v1")
app.include_router(sparky_discovery_router, prefix="/api/v1")

@app.get("/")
def read_root():
    return {"message": "Welcome to Learning Management System API"}

from DB.auth import secure_routes
secure_routes(app, public={"/", "/api/v1/login", "/api/v1/register"},
    service_only={"/api/v1/knowledge-cards/{card_id}/reflection", "/api/v1/classroom/brief/append",
        "/api/v1/sparky/discovery/cache", "/api/v1/sparky/discovery/enqueue", "/api/v1/sparky/discovery/claim",
        "/api/v1/sparky/discovery/jobs/{job_id}/finish", "/api/v1/sparky/discovery/jobs/previous",
        "/api/v1/sparky/discovery/jobs/{job_id}/renew", "/api/v1/sparky/discovery/inputs"})
