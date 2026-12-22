import os
import json
import asyncio
import random
import secrets
import string
import logging
from datetime import datetime

import aio_pika
from sqlalchemy import select, text
from prometheus_client import Counter
from common import event

provisioned = Counter("hosting_servers_provisioned_total", "Activated VPS")

from app.database import async_session
from app.models import Server

logger = logging.getLogger(__name__)


def generate_password(length=12):
    chars = string.ascii_letters + string.digits
    return "".join(secrets.choice(chars) for _ in range(length))


def generate_ip():
    return f"10.0.{random.randint(1, 254)}.{random.randint(1, 254)}"


def generate_hostname(server_id):
    return f"vps-{server_id}.hosting.local"


async def provision_server(order_id, server_id):
    async with async_session() as db:
        if not await db.scalar(
            text("""
            SELECT 1 FROM orders o JOIN servers s ON s.id=o.server_id AND s.user_id=o.user_id
            WHERE o.id=:oid AND o.server_id=:sid AND o.status='paid'
        """),
            dict(oid=order_id, sid=server_id),
        ):
            return False
        query = (
            select(Server)
            .where(Server.id == server_id)
            .with_for_update()
            .execution_options(populate_existing=True)
        )
        s = await db.scalar(query)
        if s.ip_address:
            return True
        if s.status not in ("pending", "provisioning"):
            return False
        s.status = "provisioning"
        s.updated_at = datetime.utcnow()
        await db.commit()
        await asyncio.sleep(5)
        s = await db.scalar(query)
        if s.ip_address:
            return True
        s.ip_address = generate_ip()
        s.root_password = generate_password()
        s.hostname = generate_hostname(server_id)
        s.status = "active"
        s.updated_at = datetime.utcnow()
        await db.commit()
        provisioned.inc()
        event("active", order_id=order_id, server_id=server_id)
        return True


async def on_message(message):
    try:
        body = json.loads(message.body)
        oid, sid = body["order_id"], body["server_id"]
        if any(type(x) is not int or not 0 < x < 2**31 for x in (oid, sid)):
            raise ValueError
    except (ValueError, TypeError, KeyError):
        await message.reject(requeue=False)
        event("invalid_message", "warning")
        return
    event("received", order_id=oid, server_id=sid)
    try:
        accepted = await provision_server(oid, sid)
    except Exception as exc:
        event("retry", "warning", reason=type(exc).__name__)
        await asyncio.sleep(3)
        await message.nack(requeue=True)
        return
    if not accepted:
        await message.reject(requeue=False)
        event("invalid_pair", "warning", order_id=oid, server_id=sid)
        return
    await message.ack()
    event("ack", order_id=oid, server_id=sid)


async def start_consumer():
    """Reconnect to either broker; unacknowledged messages are redelivered."""
    while True:
        for url in os.environ["RABBITMQ_URLS"].split(","):
            connection = None
            try:
                connection = await aio_pika.connect(url, timeout=3)
                disconnected = asyncio.Event()
                connection.close_callbacks.add(lambda *_: disconnected.set())
                channel = await connection.channel()
                await channel.set_qos(prefetch_count=1)
                exchange = await channel.declare_exchange(
                    "orders", aio_pika.ExchangeType.DIRECT, durable=True
                )
                queue = await channel.declare_queue(
                    "provisioning_queue",
                    durable=True,
                    arguments={"x-queue-type": "quorum"},
                )
                await queue.bind(exchange, routing_key="order.paid")
                await queue.consume(on_message)
                logger.info("Connected to broker; waiting for paid orders")
                await disconnected.wait()
            except asyncio.CancelledError:
                raise
            except Exception:
                logger.warning("Broker connection lost; trying next node")
            finally:
                if connection is not None and not connection.is_closed:
                    await connection.close()
        await asyncio.sleep(2)
