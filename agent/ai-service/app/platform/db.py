"""Async unit of work shared by the API, tools and workers."""

import json
import os
from datetime import UTC, date, datetime
from decimal import Decimal
from functools import lru_cache

from fastapi import HTTPException
from sqlalchemy import text
from sqlalchemy.ext.asyncio import create_async_engine


def url():
    dsn = os.environ["AIOPS_DATABASE_URL"]
    if not dsn.startswith("mysql+asyncmy://"):
        raise ValueError("AIOPS_DATABASE_URL must use mysql+asyncmy")
    return dsn


@lru_cache(maxsize=1)
def engine():
    return create_async_engine(
        url(),
        pool_pre_ping=True,
        pool_recycle=1200,
        isolation_level="READ COMMITTED",
        hide_parameters=True,
        connect_args={"init_command": "SET time_zone = '+00:00'"},
    )


def now():
    return datetime.now(UTC).replace(tzinfo=None)


def iso(value):
    if isinstance(value, Decimal):
        return float(value)
    if isinstance(value, datetime):
        return (
            value.isoformat() + "Z"
            if value.tzinfo is None
            else value.astimezone(UTC).isoformat().replace("+00:00", "Z")
        )
    return value.isoformat() if isinstance(value, date) else value


def timestamp(value):
    try:
        dt = datetime.fromisoformat(value)
        if dt.tzinfo:
            return dt.astimezone(UTC).replace(tzinfo=None)
    except (ValueError, TypeError):
        raise HTTPException(400, "无效的时间格式")
    raise HTTPException(400, "时间必须包含时区")


def encode(value):
    return json.dumps(value, ensure_ascii=False, allow_nan=False, default=iso)


def camel(name):
    first, *rest = name.split("_")
    return first + "".join(chunk.capitalize() for chunk in rest)


def dto(row):
    return {camel(k): iso(v) for k, v in row.items()}


class Repository:
    """Identifiers supplied to insert/update are fixed by service code, never request keys."""

    def __init__(self, conn):
        self.conn = conn

    async def run(self, sql, **params):
        return await self.conn.execute(text(sql), params)

    async def all(self, sql, **params):
        return [dict(r) for r in (await self.run(sql, **params)).mappings()]

    async def one(self, sql, **params):
        row = (await self.run(sql, **params)).mappings().first()
        return dict(row) if row else None

    async def require(self, sql, **params):
        row = await self.one(sql, **params)
        if not row:
            raise HTTPException(404, "记录不存在")
        return row

    async def insert(self, table, **fields):
        cols = ", ".join(fields)
        values = ", ".join(":" + k for k in fields)
        res = await self.run(
            f"INSERT INTO {table} ({cols}) VALUES ({values})", **fields
        )
        return res.lastrowid

    async def update(self, table, pk, **fields):
        assignments = ", ".join(f"{name}=:{name}" for name in fields)
        return await self.run(
            f"UPDATE {table} SET {assignments} WHERE id=:pk", pk=pk, **fields
        )
