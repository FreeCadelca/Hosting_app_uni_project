import json
import os
from typing import List
from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
import redis.asyncio as redis
from redis.exceptions import RedisError
from prometheus_client import Counter
from app.database import get_db
from app.models import Plan, Server, Order
from app.schemas import PlanResponse, OrderCreate, OrderResponse
from common import require, event

router = APIRouter()
cache = redis.from_url(
    os.environ["REDIS_URL"], socket_timeout=1, socket_connect_timeout=1
)
requests = Counter("hosting_cache_requests_total", "Plan cache", ["result"])
for result in ("hit", "miss", "error"):
    requests.labels(result)


@router.get("/api/products/plans", response_model=List[PlanResponse])
async def get_plans(db: AsyncSession = Depends(get_db)):
    try:
        cached = await cache.get("plans:all")
        if cached:
            requests.labels("hit").inc()
            return json.loads(cached)
        requests.labels("miss").inc()
    except RedisError:
        requests.labels("error").inc()
    plans = [
        PlanResponse.model_validate(p).model_dump()
        for p in await db.scalars(select(Plan).order_by(Plan.price_monthly))
    ]
    try:
        await cache.setex("plans:all", 300, json.dumps(plans))
    except RedisError:
        requests.labels("error").inc()
    return plans


@router.post("/api/products/order", response_model=OrderResponse)
async def create_order(
    data: OrderCreate,
    user_id: int = Depends(require("orders.create")),
    db: AsyncSession = Depends(get_db),
):

    # Get plan
    result = await db.execute(select(Plan).where(Plan.id == data.plan_id))
    plan = result.scalar_one_or_none()
    if not plan:
        raise HTTPException(status_code=404, detail="Plan not found")

    # Create server record (pending)
    server = Server(
        user_id=user_id,
        plan_id=plan.id,
        status="pending",
    )
    db.add(server)
    await db.flush()

    # Create order
    order = Order(
        user_id=user_id,
        plan_id=plan.id,
        server_id=server.id,
        amount=float(plan.price_monthly),
        status="pending",
    )
    db.add(order)
    await db.commit()
    await db.refresh(order)

    event("ordered", user_id=user_id, order_id=order.id, server_id=server.id)

    return OrderResponse(
        id=order.id,
        user_id=order.user_id,
        plan_id=order.plan_id,
        server_id=order.server_id,
        amount=float(order.amount),
        status=order.status,
        created_at=order.created_at,
    )
