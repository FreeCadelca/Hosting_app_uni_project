import os
from datetime import datetime, timedelta, timezone

import bcrypt
import jwt
from fastapi import APIRouter, Depends, HTTPException, Request
from sqlalchemy import select, text
from sqlalchemy.exc import IntegrityError
from app.database import get_db
from app.models import User
from app.schemas import (
    Credentials,
    Role,
    Assignment,
    TokenResponse,
    UserResponse,
    CLIENT_RIGHTS,
)
from common import require, event

router = APIRouter(prefix="/api/auth")
admin = APIRouter(prefix="/admin", dependencies=[Depends(require("rbac.manage"))])
profile = """SELECT u.id,u.email,u.created_at,u.role_id,r.name AS role,
 ARRAY(SELECT permission FROM role_permissions WHERE role_id=r.id ORDER BY permission) AS permissions
 FROM users u JOIN roles r ON u.role_id=r.id"""


def token(uid):
    claims = dict(user_id=uid, exp=datetime.now(timezone.utc) + timedelta(hours=24))
    return TokenResponse(
        access_token=jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")
    )


async def create(data, db, role="client"):
    role_id = await db.scalar(
        text("select id from roles where name=:role"), dict(role=role)
    )
    user = User(
        email=data.email.lower(),
        role_id=role_id,
        password_hash=bcrypt.hashpw(data.password.encode(), bcrypt.gensalt()).decode(),
    )
    db.add(user)
    await commit(db)
    event("user_created", user_id=user.id)
    return user.id


async def commit(db):
    try:
        await db.commit()
    except IntegrityError:
        raise HTTPException(409, "Already exists")


@router.get("/hello")
async def hello():
    return {"message": "hello-world"}


@router.post("/register")
async def register(data: Credentials, db=Depends(get_db)):
    return token(await create(data, db))


@router.post("/login")
async def login(data: Credentials, db=Depends(get_db)):
    user = await db.scalar(select(User).where(User.email == data.email.lower()))
    if not user or not bcrypt.checkpw(
        data.password.encode(), user.password_hash.encode()
    ):
        raise HTTPException(401, "Invalid email or password")
    return token(user.id)


@router.get("/me", response_model=UserResponse)
async def me(uid=Depends(require()), db=Depends(get_db)):
    return (
        (await db.execute(text(profile + " where u.id=:uid"), dict(uid=uid)))
        .mappings()
        .one()
    )


@admin.get("/users", response_model=list[UserResponse])
async def users(db=Depends(get_db)):
    return (await db.execute(text(profile + " order by u.id"))).mappings().all()


@admin.post("/users")
async def add_user(data: Credentials, db=Depends(get_db)):
    return {"id": await create(data, db)}


@admin.get("/roles")
async def roles(db=Depends(get_db)):
    return (
        (
            await db.execute(
                text("""select r.id,r.name,
        array(select permission from role_permissions where role_id=r.id order by permission) permissions
        from roles r order by id""")
            )
        )
        .mappings()
        .all()
    )


@admin.post("/roles")
async def add_role(data: Role, db=Depends(get_db)):
    if data.name in ("admin", "client") or not data.permissions <= CLIENT_RIGHTS:
        raise HTTPException(403, "Reserved role or permission")
    try:
        rid = await db.scalar(
            text("insert into roles(name) values(:name) returning id"),
            dict(name=data.name),
        )
    except IntegrityError:
        raise HTTPException(409, "Role already exists")
    for code in data.permissions:
        await db.execute(
            text("insert into role_permissions values(:rid,:code)"),
            dict(rid=rid, code=code),
        )
    await commit(db)
    return {"id": rid}


async def role_name(db, rid):
    name = await db.scalar(text("select name from roles where id=:rid"), dict(rid=rid))
    if not name:
        raise HTTPException(404, "Unknown role")
    return name


@admin.put("/users/{uid}/role")
async def assign(uid: int, data: Assignment, db=Depends(get_db)):
    current = await db.scalar(select(User.role_id).where(User.id == uid))
    if not current:
        raise HTTPException(404, "Unknown user")
    if "admin" in [await role_name(db, current), await role_name(db, data.role_id)]:
        raise HTTPException(403, "Protected administrator")
    await db.execute(
        text("update users set role_id=:rid where id=:uid"),
        dict(rid=data.role_id, uid=uid),
    )
    await commit(db)
    event("role_assigned", user_id=uid, role_id=data.role_id)
    return data


@admin.put("/roles/{rid}/permissions/{code}")
@admin.delete("/roles/{rid}/permissions/{code}")
async def permission(rid: int, code: str, request: Request, db=Depends(get_db)):
    if code not in CLIENT_RIGHTS or await role_name(db, rid) in ("admin", "client"):
        raise HTTPException(403, "Protected permission or role")
    query = (
        "insert into role_permissions values(:rid,:code) on conflict do nothing"
        if request.method == "PUT"
        else "delete from role_permissions where role_id=:rid and permission=:code"
    )
    await db.execute(text(query), dict(rid=rid, code=code))
    await commit(db)
    event("permission_changed", role_id=rid, permission=code, method=request.method)
    return {"id": rid, "permission": code}


router.include_router(admin)
