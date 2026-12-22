from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import select
from prometheus_client import Counter
from app.database import get_db
from app.models import Order
from app.schemas import PayRequest, PayResponse
from common import require, event

router = APIRouter()
paid = Counter("hosting_orders_paid_total", "New payments")


@router.post("/api/payment/pay", response_model=PayResponse)
async def pay(data: PayRequest, uid=Depends(require("orders.pay")), db=Depends(get_db)):
    order = await db.scalar(
        select(Order).where(Order.id == data.order_id).with_for_update()
    )
    if not order:
        raise HTTPException(404, "Unknown order")
    if order.user_id != uid:
        raise HTTPException(403, "Not your order")
    if order.status != "paid":
        order.status = "paid"
        await db.commit()
        paid.inc()
        event("paid", order_id=order.id, server_id=order.server_id)
    return PayResponse(order_id=order.id, status="paid", message="Payment accepted")
