import asyncio
import base64
import hashlib
import os
import secrets
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from typing import Literal

import bcrypt
import jwt
from fastapi import APIRouter, Depends, Header, HTTPException, Request
from pydantic import BaseModel, Field

from .db import Repository, dto, engine, now

router = APIRouter(prefix="/api")


def key():
    secret = base64.b64decode(os.environ["AIOPS_JWT_SECRET"], validate=True)
    if len(secret) < 32:
        raise RuntimeError("JWT key too short")
    return secret, (
        "HS512" if len(secret) >= 64 else "HS384" if len(secret) >= 48 else "HS256"
    )


def digest(value):
    return hashlib.sha256(value.encode()).hexdigest()


def bearer(header):
    scheme, _, token = (header or "").partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise HTTPException(401, "请先登录")
    return token


def claims(token):
    secret, alg = key()
    try:
        result = jwt.decode(
            token,
            secret,
            algorithms=[alg],
            options={"require": ["sub", "uid", "iat", "exp"]},
        )
        if type(result["uid"]) is int:
            return result
    except jwt.InvalidTokenError as exc:
        raise HTTPException(401, "登录已过期或凭证无效") from exc
    raise HTTPException(401, "凭证无效")


async def encrypt(password):
    if not 12 <= len(password) or len(password.encode()) > 72 or not password.strip():
        raise HTTPException(400, "密码至少 12 个字符，最多 72 字节")
    return (
        await asyncio.to_thread(bcrypt.hashpw, password.encode(), bcrypt.gensalt(10))
    ).decode()


async def matches(password, encoded):
    return await asyncio.to_thread(
        bcrypt.checkpw, password.encode()[:72], encoded.encode()
    )


class Access(Repository):
    async def identify(self, token):
        data = claims(token)
        if await self.one(
            "SELECT digest FROM ai_token_revocation WHERE digest=:d", d=digest(token)
        ):
            raise HTTPException(401, "凭证已撤销")
        await self.as_user(data["uid"])
        if self.user["username"] != data["sub"]:
            raise HTTPException(401)
        self.token = token
        self.expires = datetime.fromtimestamp(data["exp"], UTC).replace(tzinfo=None)
        return self

    async def as_user(self, uid):
        self.user = await self.one(
            "SELECT id,username,status FROM sys_user WHERE id=:id AND status='ACTIVE'",
            id=uid,
        )
        if not self.user:
            raise HTTPException(401, "用户不可用")
        self.uid = uid
        return self

    async def workspace(self, cid=None, level="read", lock=False):
        cluster = await self.require(
            "SELECT id,cluster_name name FROM ops_cluster WHERE status='ACTIVE' AND "
            + ("id=:cid" if cid is not None else "cluster_name='default-cluster'")
            + (" FOR UPDATE" if lock else ""),
            cid=cid,
        )
        m = await self.one(
            "SELECT role,status FROM ops_cluster_member WHERE user_id=:u AND cluster_id=:c AND status='ACTIVE'",
            u=self.uid,
            c=cluster["id"],
        )
        allowed = {
            "read": {"ADMIN", "OPERATOR", "VIEWER"},
            "operate": {"ADMIN", "OPERATOR"},
            "admin": {"ADMIN"},
        }
        if not m or m["role"] not in allowed[level]:
            raise HTTPException(403, "当前成员无此权限")
        return cluster | m

    async def node(self, sid, level="read", lock=False):
        node = await self.require(
            "SELECT * FROM ops_node WHERE id=:s" + (" FOR UPDATE" if lock else ""),
            s=sid,
        )
        role = (await self.workspace(node["cluster_id"], level))["role"]
        return node | {"role": role}

    async def audit(self, cid, action, target, detail):
        await self.insert(
            "ops_action_audit",
            cluster_id=cid,
            actor_user_id=self.uid,
            action=action,
            target_id=target,
            detail=detail,
            created_at=now(),
        )

    async def member(self, *, username=None, uid=None, role=None, status=None):
        cid = (await self.workspace(level="admin", lock=True))["id"]
        if username:
            uid = (
                await self.require(
                    "SELECT id FROM sys_user WHERE username=:name AND status='ACTIVE'",
                    name=username,
                )
            )["id"]
            await self.insert(
                "ops_cluster_member",
                user_id=uid,
                cluster_id=cid,
                role=role,
                status="ACTIVE",
                created_at=now(),
                updated_at=now(),
            )
        else:
            m = await self.require(
                "SELECT * FROM ops_cluster_member WHERE cluster_id=:c AND user_id=:u FOR UPDATE",
                c=cid,
                u=uid,
            )
            removing_admin = (
                m["role"] == "ADMIN"
                and m["status"] == "ACTIVE"
                and (status == "DISABLED" or role and role != "ADMIN")
            )
            if removing_admin and not await self.one(
                """SELECT m.id FROM ops_cluster_member m JOIN sys_user u ON m.user_id=u.id
                WHERE m.cluster_id=:c AND m.user_id<>:u AND m.role='ADMIN' AND m.status='ACTIVE' AND u.status='ACTIVE'""",
                c=cid,
                u=uid,
            ):
                raise HTTPException(409, "必须保留一位管理员")
            await self.update(
                "ops_cluster_member",
                m["id"],
                role=role or m["role"],
                status=status or m["status"],
                updated_at=now(),
            )
        await self.audit(
            cid, "MEMBER_ADD" if username else "MEMBER_UPDATE", uid, role or status
        )


@asynccontextmanager
async def transaction(token=None, *, worker_user=None):
    async with engine().begin() as conn:
        db = Access(conn)
        if worker_user is not None:
            yield await db.as_user(worker_user)
        else:
            yield await db.identify(token)


async def auth(authorization: str | None = Header(None)):
    async with transaction(bearer(authorization)) as db:
        yield db


DB = Depends(auth, scope="function")


class Credentials(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=1024)


class Registration(Credentials):
    username: str = Field(pattern=r"^[a-zA-Z0-9]{3,15}$")


class Password(BaseModel):
    currentPassword: str
    newPassword: str


class Role(BaseModel):
    role: Literal["ADMIN", "OPERATOR", "VIEWER"]


class Add(Role):
    username: str = Field(min_length=1, max_length=64)


class Status(BaseModel):
    status: Literal["ACTIVE", "DISABLED"]


@router.post("/auth/register", status_code=201)
async def register(body: Registration):
    hashed = await encrypt(body.password)
    async with engine().begin() as c:
        db = Repository(c)
        if await db.one("SELECT id FROM sys_user WHERE username=:u", u=body.username):
            raise HTTPException(400, "用户名已存在")
        await db.insert(
            "sys_user",
            username=body.username,
            password_hash=hashed,
            created_at=now(),
            updated_at=now(),
        )


@router.post("/auth/login")
async def login(body: Credentials, request: Request):
    async with engine().begin() as c:
        db = Repository(c)
        user = await db.one(
            "SELECT * FROM sys_user WHERE username=:u AND status='ACTIVE'",
            u=body.username,
        )
        ok = bool(user and await matches(body.password, user["password_hash"]))
        await db.insert(
            "sys_login_log",
            username=body.username,
            success=ok,
            remote_ip=request.client.host if request.client else None,
            created_at=now(),
        )
    if not ok:
        raise HTTPException(401, "用户名或密码错误")
    secret, alg = key()
    issued = datetime.now(UTC)
    expires = issued + timedelta(
        seconds=int(os.getenv("AIOPS_JWT_TTL_SECONDS", "7200"))
    )
    token = jwt.encode(
        {
            "sub": user["username"],
            "uid": user["id"],
            "iat": issued,
            "exp": expires,
            "jti": secrets.token_hex(16),
        },
        secret,
        algorithm=alg,
    )
    return {"accessToken": token, "tokenType": "Bearer", "expiresAt": expires}


@router.get("/auth/me")
async def me(db=DB):
    return db.user


@router.post("/auth/logout", status_code=204)
async def logout(db=DB):
    await db.run(
        "INSERT INTO ai_token_revocation VALUES (:d,:e) ON DUPLICATE KEY UPDATE expires_at=:e",
        d=digest(db.token),
        e=db.expires,
    )


@router.post("/auth/change-password", status_code=204)
async def change(body: Password, db=DB):
    row = await db.require(
        "SELECT password_hash FROM sys_user WHERE id=:u FOR UPDATE", u=db.uid
    )
    if not await matches(body.currentPassword, row["password_hash"]):
        raise HTTPException(400, "当前密码不正确")
    await db.update(
        "sys_user",
        db.uid,
        password_hash=await encrypt(body.newPassword),
        updated_at=now(),
    )


@router.get("/workspace")
async def workspace(db=DB):
    return await db.workspace()


@router.get("/workspace/audit")
async def audit(db=DB):
    c = await db.workspace(level="admin")
    return await db.all(
        "SELECT id,actor_user_id,action,target_id,detail,created_at FROM ops_action_audit WHERE cluster_id=:c ORDER BY id DESC LIMIT 100",
        c=c["id"],
    )


@router.get("/workspace/members")
async def members(db=DB):
    c = await db.workspace(level="admin")
    return [
        dto(r)
        for r in await db.all(
            "SELECT m.user_id,u.username,m.role,m.status FROM ops_cluster_member m JOIN sys_user u ON u.id=m.user_id WHERE m.cluster_id=:c ORDER BY m.id",
            c=c["id"],
        )
    ]


@router.post("/workspace/members")
async def add(body: Add, db=DB):
    await db.member(**body.model_dump())


@router.patch("/workspace/members/{userId}/role")
async def role(userId: int, body: Role, db=DB):
    await db.member(uid=userId, role=body.role)


@router.patch("/workspace/members/{userId}/status")
async def status(userId: int, body: Status, db=DB):
    await db.member(uid=userId, status=body.status)


@router.delete("/workspace/members/{userId}")
async def disable(userId: int, db=DB):
    await db.member(uid=userId, status="DISABLED")


async def bootstrap(username):
    async with engine().begin() as conn:
        db = Access(conn)
        cluster = await db.require(
            "SELECT * FROM ops_cluster WHERE cluster_name='default-cluster' FOR UPDATE"
        )
        cid = cluster["id"]
        if cluster["bootstrap_completed_at"] or await db.one(
            "SELECT id FROM ops_cluster_member WHERE cluster_id=:c", c=cid
        ):
            raise RuntimeError("Workspace already initialized")
        uid = (
            await db.require(
                "SELECT id FROM sys_user WHERE username=:u AND status='ACTIVE'",
                u=username,
            )
        )["id"]
        await db.as_user(uid)
        await db.insert(
            "ops_cluster_member",
            cluster_id=cid,
            user_id=uid,
            role="ADMIN",
            status="ACTIVE",
            created_at=now(),
            updated_at=now(),
        )
        await db.update(
            "ops_cluster",
            cid,
            bootstrap_user_id=uid,
            bootstrap_completed_at=now(),
            updated_at=now(),
        )
        await db.audit(cid, "BOOTSTRAP", uid, "ADMIN")


if __name__ == "__main__":
    import sys

    async def setup():
        try:
            await bootstrap(sys.argv[1])
        finally:
            await engine().dispose()

    asyncio.run(setup())
