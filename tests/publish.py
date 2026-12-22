"""Inject only test order IDs from inside the payment pod."""

import asyncio
import json
import os
import sys
import aio_pika


async def main():
    async with await aio_pika.connect(
        os.environ["RABBITMQ_URLS"].split(",")[0]
    ) as conn:
        channel = await conn.channel(publisher_confirms=True, on_return_raises=True)
        exchange = await channel.get_exchange("orders")
        data = dict(order_id=int(sys.argv[1]), server_id=int(sys.argv[2]))
        await exchange.publish(
            aio_pika.Message(body=json.dumps(data).encode(), delivery_mode=2),
            routing_key="order.paid",
            mandatory=True,
            timeout=5,
        )


asyncio.run(main())
