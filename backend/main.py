"""Configure the FastAPI application and register its routes."""
import logging
import os
from time import perf_counter

import psycopg
from fastapi import FastAPI
from fastapi.exceptions import RequestValidationError
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse

from api_dependencies import auth_router, require_user
from routes.chat import ChatRequest, ChatResponse, chat, rag_chat, router as chat_router
from routes.health import health, router as health_router
from pms_config import PMSError
from pms_worker import lifespan
from postgres_store import StorageError
from routes.pms import router as pms_router
from routes.integrations import cloudbeds_connection, router as integrations_router

logger = logging.getLogger(__name__)

app = FastAPI(title="Virgo Hotel API", version="0.1.0", lifespan=lifespan)
app.add_middleware(
    CORSMiddleware,
    allow_origins=[os.getenv("FRONTEND_ORIGIN", "http://localhost:5173")],
    allow_credentials=True,
    allow_methods=["GET", "POST"],
    allow_headers=["Content-Type", "Authorization"],
)


@app.middleware("http")
async def prevent_pms_response_storage(request, call_next):
    started = perf_counter()
    response = await call_next(request)
    path = request.url.path
    if path.startswith(("/auth/", "/hotels", "/pms/", "/integrations/", "/webhooks/")):
        response.headers["Cache-Control"] = "no-store"
    if path.startswith("/hotels/") and path.rstrip("/").endswith(("/dashboard", "/chat", "/chat/rag")):
        elapsed_ms = (perf_counter() - started) * 1000
        response.headers.append("Server-Timing", f"app;dur={elapsed_ms:.1f}")
    return response


@app.exception_handler(RequestValidationError)
async def validation_error(request, exc):
    # Never echo submitted passwords or request bodies in validation responses.
    return JSONResponse(status_code=422, content={"detail": [
        {"loc": list(error["loc"]), "msg": error["msg"], "type": error["type"]}
        for error in exc.errors()
    ]})

@app.exception_handler(PMSError)
@app.exception_handler(StorageError)
async def pms_error(request, exc):
    return JSONResponse(status_code=503, content={"detail": (
        str(exc) if isinstance(exc, PMSError) else "pms_cache_unavailable"
    )})


@app.exception_handler(psycopg.Error)
async def database_error(request, exc):

    logger.error(
        "Database request failed: %s",
        repr(exc),
        exc_info=True
    )

    return JSONResponse(
        status_code=503,
        content={
            "detail": "Database request failed. Check backend logs and database settings.",
            "error": str(exc)
        },
    )


app.include_router(auth_router)
app.include_router(health_router)
app.include_router(pms_router)
app.include_router(chat_router)
app.include_router(integrations_router)
