"""One Uvicorn process per pod. Never log request bodies, tokens or SQL parameters."""

import json
import logging
import os
import time
from datetime import datetime, timezone

from fastapi import Depends, HTTPException
from fastapi.responses import JSONResponse
from fastapi.security import HTTPBearer
from prometheus_client import Counter, Histogram, start_http_server
from sqlalchemy import text
from sqlalchemy.exc import SQLAlchemyError
from app.database import async_session

service = os.environ["SERVICE"]
pod = os.getenv("HOSTNAME")
requests = Counter(
    "hosting_http_requests_total",
    "Completed requests",
    ["service", "method", "route", "status"],
)
duration = Histogram(
    "hosting_http_request_duration_seconds", "Latency", ["service", "method", "route"]
)
bearer = HTTPBearer(auto_error=False)


def event(name, level="info", **fields):
    print(
        json.dumps(
            dict(
                time=datetime.now(timezone.utc).isoformat(),
                component=service,
                pod=pod,
                level=level,
                event=name,
                **fields,
            )
        ),
        flush=True,
    )


def require(permission=None):
    async def authorize(credentials=Depends(bearer)):
        import jwt

        if not credentials:
            raise HTTPException(401, "Sign in first")
        try:
            uid = jwt.decode(
                credentials.credentials,
                os.environ["JWT_SECRET"],
                algorithms=["HS256"],
                options={"require": ["exp", "user_id"]},
            )["user_id"]
        except jwt.InvalidTokenError:
            raise HTTPException(401, "Invalid or expired token")
        async with async_session() as db:
            row = (
                (
                    await db.execute(
                        text("""
                SELECT u.id,r.name AS role,ARRAY(SELECT permission FROM role_permissions
                    WHERE role_id=r.id ORDER BY permission) AS permissions
                FROM users u JOIN roles r ON r.id=u.role_id WHERE u.id=:uid
            """),
                        dict(uid=uid),
                    )
                )
                .mappings()
                .one_or_none()
            )
        if not row:
            raise HTTPException(401, "Unknown user")
        if permission and permission not in row.permissions:
            raise HTTPException(403, "Permission denied")
        return uid

    return authorize


def instrument(app):
    start_http_server(9101)
    logging.getLogger("aiormq").disabled = True
    event("started")

    @app.get("/ready")
    async def ready():
        async with async_session() as db:
            await db.execute(text("select 1"))
        return {"ready": True}

    @app.middleware("http")
    async def measure(request, call_next):
        start = time.monotonic()
        try:
            response = await call_next(request)
        except (SQLAlchemyError, OSError, TimeoutError):
            response = JSONResponse({"detail": "Database unavailable"}, 503)
        except Exception as exc:
            event("internal_error", "error", reason=type(exc).__name__)
            response = JSONResponse({"detail": "Internal error"}, 500)
        route = getattr(request.scope.get("route"), "path", "unknown")
        method = (
            request.method
            if request.method in {"GET", "POST", "HEAD", "PUT", "DELETE"}
            else "other"
        )
        labels = (service, method, route)
        requests.labels(*labels, response.status_code).inc()
        duration.labels(*labels).observe(time.monotonic() - start)
        if route not in ("/health", "/ready"):
            event(
                "http",
                route=route,
                status=response.status_code,
                request_id=request.headers.get("x-request-id"),
            )
        if service == "product":
            response.headers["X-Served-By"] = pod
        return response
