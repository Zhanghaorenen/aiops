import asyncio

from alembic import context
from app.platform.db import engine


def migrate(connection):
    context.configure(connection=connection, compare_type=True)
    with context.begin_transaction():
        context.run_migrations()


async def run():
    db = engine()
    try:
        async with db.connect() as conn:
            await conn.run_sync(migrate)
    finally:
        await db.dispose()


asyncio.run(run())
