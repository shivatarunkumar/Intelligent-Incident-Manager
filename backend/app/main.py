"""IIM API entry point: `make api` (uvicorn app.main:app on :8000)."""

import logging
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware

from app import db
from app.config import get_settings
from app.live import hub
from app.routes import router

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)-5s %(name)s %(message)s", datefmt="%H:%M:%S")


@asynccontextmanager
async def lifespan(_: FastAPI):
    settings = get_settings()
    await db.open_pool(settings.database_url)
    hub.start(settings.database_url)
    yield
    await hub.stop()
    await db.close_pool()


app = FastAPI(title="Intelligent Incident Manager API", version="1.0", lifespan=lifespan)
app.add_middleware(CORSMiddleware, allow_origins=get_settings().cors_origins, allow_methods=["*"], allow_headers=["*"])
app.include_router(router)
