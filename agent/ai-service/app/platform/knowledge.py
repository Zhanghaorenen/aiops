import os
import secrets
from typing import Literal

from fastapi import APIRouter, Depends, Header, HTTPException
from pydantic import BaseModel, Field

from .db import dto, now
from .security import DB

router = APIRouter(prefix="/api")
KB = "/knowledge-bases"
DOC = KB + "/{kb}/documents"


def rag_key(key: str | None = Header(None, alias="X-RAG-Service-Key")):
    expected = os.getenv("AIOPS_RAG_SERVICE_KEY", "")
    if len(expected) < 32 or not secrets.compare_digest(expected, key or ""):
        raise HTTPException(403, "无效的索引服务凭证")


class Base(BaseModel):
    name: str = Field(min_length=1, max_length=160)
    description: str | None = Field(None, max_length=1000)


class Document(BaseModel):
    originalFilename: str = Field(min_length=1, max_length=255)
    sizeBytes: int = Field(gt=0, le=10 * 1024 * 1024)
    mimeType: str = Field(max_length=120)
    sha256: str = Field(pattern="^[a-f0-9]{64}$")
    storageKey: str = Field(pattern="^[a-f0-9]{32}$")


class Index(BaseModel):
    status: Literal["PROCESSING", "READY", "FAILED"]
    chunkCount: int | None = Field(None, ge=0)
    embeddingVersion: str | None = Field(None, max_length=100)
    errorCode: str | None = Field(None, max_length=80)


async def own(db, kb, write=False, active=False):
    row = await db.require(
        "SELECT * FROM knowledge_base WHERE id=:k AND owner_user_id=:u"
        + (" FOR UPDATE" if write else ""),
        k=kb,
        u=db.uid,
    )
    if active and row["status"] != "ACTIVE":
        raise HTTPException(409, "知识库正在删除")
    return dto(row)


async def document(db, kb, doc, write=False):
    await own(db, kb, write, write)
    return dto(
        await db.require(
            "SELECT * FROM knowledge_document WHERE kb_id=:k AND id=:d"
            + (" FOR UPDATE" if write else ""),
            k=kb,
            d=doc,
        )
    )


@router.get(KB)
async def bases(db=DB):
    return [
        dto(r)
        for r in await db.all(
            "SELECT * FROM knowledge_base WHERE owner_user_id=:u ORDER BY id DESC",
            u=db.uid,
        )
    ]


@router.post(KB)
async def create(body: Base, db=DB):
    id = await db.insert(
        "knowledge_base",
        name=body.name,
        description=body.description,
        owner_user_id=db.uid,
        status="ACTIVE",
        created_at=now(),
        updated_at=now(),
    )
    return await own(db, id)


@router.get(KB + "/{id}")
async def get(id: int, db=DB):
    return await own(db, id)


@router.put(KB + "/{id}")
async def update(id: int, body: Base, db=DB):
    await own(db, id, True, True)
    await db.update(
        "knowledge_base",
        id,
        name=body.name,
        description=body.description,
        updated_at=now(),
    )
    return await own(db, id)


@router.delete(KB + "/{id}")
async def delete_base(id: int, db=DB):
    await own(db, id, True)
    await db.update("knowledge_base", id, status="DELETING", updated_at=now())
    await db.run(
        "UPDATE knowledge_document SET status='DELETING',updated_at=UTC_TIMESTAMP(6) WHERE kb_id=:k",
        k=id,
    )


@router.get(DOC)
async def documents(kb: int, db=DB):
    await own(db, kb)
    return [
        dto(r)
        for r in await db.all(
            "SELECT * FROM knowledge_document WHERE kb_id=:k ORDER BY id DESC", k=kb
        )
    ]


@router.get(DOC + "/{doc}")
async def read(kb: int, doc: int, db=DB):
    return await document(db, kb, doc)


@router.post(DOC, dependencies=[Depends(rag_key)])
async def register(kb: int, body: Document, db=DB):
    await own(db, kb, True, True)
    id = await db.insert(
        "knowledge_document",
        kb_id=kb,
        original_filename=body.originalFilename,
        mime_type=body.mimeType,
        sha256=body.sha256,
        size_bytes=body.sizeBytes,
        storage_key=body.storageKey,
        status="PENDING",
        created_at=now(),
        updated_at=now(),
    )
    return await document(db, kb, id)


@router.post(DOC + "/{doc}/reindex", dependencies=[Depends(rag_key)])
async def reindex(kb: int, doc: int, db=DB):
    row = await document(db, kb, doc, True)
    if row["status"] not in ("READY", "FAILED"):
        raise HTTPException(409)
    await db.update(
        "knowledge_document",
        doc,
        status="PENDING",
        index_version=row["indexVersion"] + 1,
        chunk_count=None,
        error_code=None,
        updated_at=now(),
    )
    return await document(db, kb, doc)


@router.delete(DOC + "/{doc}")
async def delete_doc(kb: int, doc: int, db=DB):
    await own(db, kb, True)
    await document(db, kb, doc)
    await db.update("knowledge_document", doc, status="DELETING", updated_at=now())


@router.patch(
    "/internal/knowledge/documents/{doc}/index-status", dependencies=[Depends(rag_key)]
)
async def index(doc: int, body: Index, db=DB):
    kb = (await db.require("SELECT kb_id FROM knowledge_document WHERE id=:d", d=doc))[
        "kb_id"
    ]
    row = await document(db, kb, doc, True)
    if row["status"] != ("PENDING" if body.status == "PROCESSING" else "PROCESSING"):
        raise HTTPException(409, "索引任务状态冲突")
    if body.status == "READY" and (not body.chunkCount or not body.embeddingVersion):
        raise HTTPException(400, "索引缺少分块或版本")
    await db.update(
        "knowledge_document",
        doc,
        status=body.status,
        embedding_version=body.embeddingVersion,
        chunk_count=body.chunkCount,
        error_code=body.errorCode,
        updated_at=now(),
    )


@router.delete("/internal/knowledge/documents/{doc}", dependencies=[Depends(rag_key)])
async def purge_doc(doc: int, db=DB):
    row = await db.require("SELECT kb_id FROM knowledge_document WHERE id=:d", d=doc)
    await own(db, row["kb_id"], True)
    if not (
        await db.run(
            "DELETE FROM knowledge_document WHERE id=:d AND status='DELETING'", d=doc
        )
    ).rowcount:
        raise HTTPException(409)


@router.delete("/internal/knowledge/bases/{kb}", dependencies=[Depends(rag_key)])
async def purge_base(kb: int, db=DB):
    await own(db, kb, True)
    if not (
        await db.run(
            "DELETE FROM knowledge_base WHERE id=:k AND status='DELETING'", k=kb
        )
    ).rowcount:
        raise HTTPException(409)
