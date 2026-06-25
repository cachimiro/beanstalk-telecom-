import os
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.middleware.cors import CORSMiddleware
from slowapi import _rate_limit_exceeded_handler
from slowapi.errors import RateLimitExceeded

from api.config import settings
from api.limiter import limiter
from api.routers import webhook, auth, users, jobs, settings as settings_router, agent


@asynccontextmanager
async def lifespan(app: FastAPI):
    # Ensure temp dir exists
    os.makedirs(settings.temp_dir, exist_ok=True)
    yield


app = FastAPI(
    title="3CX Transcription System",
    version="1.0.0",
    docs_url="/api/docs" if settings.DEBUG_MODE else None,
    redoc_url=None,
    lifespan=lifespan,
)

app.state.limiter = limiter
app.add_exception_handler(RateLimitExceeded, _rate_limit_exceeded_handler)

app.add_middleware(
    CORSMiddleware,
    allow_origins=[settings.APP_URL, "http://localhost:3000"],
    allow_credentials=True,
    allow_methods=["*"],
    allow_headers=["*"],
)

# Routers
app.include_router(webhook.router, prefix="/webhook", tags=["webhooks"])
app.include_router(auth.router, prefix="/api/auth", tags=["auth"])
app.include_router(users.router, prefix="/api/users", tags=["users"])
app.include_router(jobs.router, prefix="/api/jobs", tags=["jobs"])
app.include_router(settings_router.router, prefix="/api/settings", tags=["settings"])
app.include_router(agent.router, prefix="/api/agent", tags=["agent"])


@app.get("/api/health")
async def health():
    return {"status": "ok"}
