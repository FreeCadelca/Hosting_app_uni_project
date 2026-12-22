import asyncio
import os
from sqlalchemy import text
from app.database import async_session
from app.routes import create, Credentials


async def bootstrap():
    data = Credentials(
        email="admin@hosting.test", password=os.environ["ADMIN_PASSWORD"]
    )
    async with async_session() as db:
        role = await db.scalar(
            text(
                "select name from users join roles on roles.id=users.role_id where email=:email"
            ),
            dict(email=data.email),
        )
        if role is None:
            await create(data, db, "admin")
        elif role != "admin":
            raise RuntimeError("Address already belongs to a client")


if __name__ == "__main__":
    asyncio.run(bootstrap())
