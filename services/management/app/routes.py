import asyncio
import secrets
import time
from datetime import datetime
from typing import Literal
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from app.database import get_db, async_session
from app.models import Server
from app.schemas import ServerResponse, ActionResponse
from common import require, event

router = APIRouter(prefix="/api/servers")


async def owned(db, sid, uid, lock=False):
    query = select(Server).where(Server.id == sid)
    server = await db.scalar(query.with_for_update() if lock else query)
    if not server:
        raise HTTPException(404, "Unknown server")
    if server.user_id != uid:
        raise HTTPException(403, "Not your server")
    return server


@router.get("/", response_model=list[ServerResponse])
async def servers(wait_for: int | None = None, uid=Depends(require("servers.read"))):
    deadline = time.monotonic() + 20
    while True:
        async with async_session() as db:
            if (
                wait_for is None
                or (await owned(db, wait_for, uid)).status
                not in ("pending", "provisioning")
                or time.monotonic() >= deadline
            ):
                return list(
                    await db.scalars(
                        select(Server)
                        .where(Server.user_id == uid)
                        .order_by(Server.id.desc())
                    )
                )
        await asyncio.sleep(0.5)


@router.post("/{sid}/reset-password", response_model=ActionResponse)
async def reset(sid: int, uid=Depends(require("servers.reset")), db=Depends(get_db)):
    s = await owned(db, sid, uid, True)
    if not s.ip_address or s.status not in ("active", "stopped"):
        raise HTTPException(409, "Server not provisioned")
    s.root_password = secrets.token_urlsafe(16)
    s.updated_at = datetime.utcnow()
    await db.commit()
    event("reset", server_id=sid)
    return ActionResponse(
        server_id=sid,
        status=s.status,
        action="reset-password",
        message="New password",
        new_password=s.root_password,
    )


@router.post(
    "/{sid}/{action}", response_model=ActionResponse, response_model_exclude_none=True
)
async def control(
    sid: int,
    action: Literal["start", "stop", "reboot"],
    uid=Depends(require("servers.control")),
    db=Depends(get_db),
):
    s = await owned(db, sid, uid, True)
    if s.status != ("stopped" if action == "start" else "active"):
        raise HTTPException(409, "Invalid state")
    if action == "reboot":
        await asyncio.sleep(2)
    s.status = "stopped" if action == "stop" else "active"
    s.updated_at = datetime.utcnow()
    await db.commit()
    event(action, server_id=sid)
    return ActionResponse(
        server_id=sid, status=s.status, action=action, message=f"Server {s.status}"
    )
