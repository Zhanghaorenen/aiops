"""One saver instance is bound to exactly one authorized business lease."""

import json
from contextlib import asynccontextmanager
from dataclasses import dataclass

from langgraph.checkpoint.base import (
    WRITES_IDX_MAP,
    BaseCheckpointSaver,
    CheckpointTuple,
)
from langgraph.checkpoint.serde.jsonplus import JsonPlusSerializer
from pydantic import BaseModel

from ..agents.checkpoint import _PRIVATE
from ..memory.schemas import SECRET
from .db import encode, engine
from .security import Access


class LeaseLost(RuntimeError):
    """A different worker or turn now owns this business object."""


@dataclass(frozen=True)
class Lease:
    uid: int
    key: str
    token: str
    generation: int = 0
    request: str | None = None

    @property
    def kind(self):
        return "CHAT" if self.request else "INCIDENT"

    @property
    def thread(self):
        return (
            f"chat:{self.key}:{self.request}"
            if self.request
            else f"incident:{self.key}"
        )

    async def fence(self, db):
        if self.request:
            row = await db.one(
                """SELECT id FROM ai_chat_session WHERE id=:i AND user_id=:u AND active_request=:r
              AND status='ACTIVE' AND lease_token=:t AND lease_until>UTC_TIMESTAMP(6) FOR UPDATE""",
                i=self.key,
                u=self.uid,
                r=self.request,
                t=self.token,
            )
        else:
            row = await db.one(
                """SELECT incident_id FROM ops_investigation_run WHERE id=:i AND requested_by=:u
             AND lease_token=:t AND lease_generation=:g AND status='RUNNING' AND lease_until>UTC_TIMESTAMP(6) FOR UPDATE""",
                i=self.key,
                u=self.uid,
                t=self.token,
                g=self.generation,
            )
        if not row:
            raise LeaseLost(self.thread)
        await db.as_user(self.uid)
        if not self.request:
            target = await db.require(
                "SELECT server_id FROM ops_incident WHERE id=:i", i=row["incident_id"]
            )
            await db.node(target["server_id"])
        return row


def sanitize(obj):
    if isinstance(obj, BaseModel):
        return obj.model_copy(update={k: sanitize(v) for k, v in vars(obj).items()})
    if isinstance(obj, dict):
        return {k: sanitize(v) for k, v in obj.items() if not _PRIVATE.search(str(k))}
    if isinstance(obj, (tuple, list, set)):
        return type(obj)(sanitize(v) for v in obj)
    if isinstance(obj, BaseException):
        return type(obj).__name__
    if isinstance(obj, str) and SECRET.search(obj):
        return "[REDACTED]"
    return obj


class AsyncMySQLSaver(BaseCheckpointSaver):
    def __init__(self, lease):
        names = [
            "TaskPlan",
            "AgentTask",
            "EvidenceItem",
            "AgentResult",
            "Finding",
            "Synthesis",
        ]
        super().__init__(
            serde=JsonPlusSerializer(
                pickle_fallback=False,
                allowed_msgpack_modules=[
                    ("app.agents.multi_agent.schemas", n) for n in names
                ],
            )
        )
        self.lease = lease
        self.thread = lease.thread

    def get_next_version(self, current, channel=None):
        if isinstance(current, str):
            prefix = current.split(".", 1)[0]
            if not prefix.isdecimal():
                raise ValueError("Unrecognized legacy channel version")
            return str(int(prefix) + 1).zfill(len(prefix)) + ".0"
        return super().get_next_version(current, channel)

    def config(self, ns="", cid=None):
        values = {"thread_id": self.thread, "checkpoint_ns": ns}
        if cid:
            values["checkpoint_id"] = cid
        return {"configurable": values}

    def unpack(self, config):
        c = config["configurable"]
        if c.get("thread_id") != self.thread:
            raise ValueError("Thread scope mismatch")
        ns = c.get("checkpoint_ns", "")
        if len(ns) > 900 or not ns.isascii():
            raise ValueError("Invalid namespace")
        return ns, c.get("checkpoint_id")

    @asynccontextmanager
    async def locked(self):
        async with engine().begin() as conn:
            db = Access(conn)
            await self.lease.fence(db)
            lease = self.lease
            row = await db.one(
                "SELECT * FROM ai_graph_thread WHERE thread_id=:t FOR UPDATE",
                t=self.thread,
            )
            if not row:
                await db.insert(
                    "ai_graph_thread",
                    thread_id=self.thread,
                    kind=lease.kind,
                    user_id=lease.uid,
                    object_id=lease.key,
                    status="RUNNING",
                )
            elif (
                row["user_id"] != lease.uid
                or row["kind"] != lease.kind
                or row["object_id"] != lease.key
            ):
                raise LeaseLost("Thread owner mismatch")
            elif row["status"] != "RUNNING":
                await db.run(
                    "UPDATE ai_graph_thread SET status='RUNNING' WHERE thread_id=:t",
                    t=self.thread,
                )
            yield db

    def load(self, row):
        if row["codec"] == "legacy-json":
            return json.loads(row["body"])
        if row["codec"] not in {"msgpack", "null", "bytes", "bytearray"}:
            raise ValueError("Unsupported checkpoint codec")
        return self.serde.loads_typed((row["codec"], row["body"]))

    async def read(self, db, row):
        ns, cid = row["ns"], row["cid"]
        writes = await db.all(
            """SELECT * FROM ai_graph_write WHERE thread_id=:t AND ns=:n AND cid=:c
           ORDER BY task_path,task_id,idx""",
            t=self.thread,
            n=ns,
            c=cid,
        )
        parent = self.config(ns, row["parent_id"]) if row["parent_id"] else None
        return CheckpointTuple(
            self.config(ns, cid),
            self.load(row),
            json.loads(row["metadata_json"]),
            parent,
            [(w["task_id"], w["channel"], self.load(w)) for w in writes],
        )

    async def aget_tuple(self, config):
        ns, cid = self.unpack(config)
        async with self.locked() as db:
            row = await db.one(
                """SELECT * FROM ai_graph_checkpoint WHERE thread_id=:t AND ns=:n
               AND (:c IS NULL OR cid=:c) ORDER BY cid DESC LIMIT 1""",
                t=self.thread,
                n=ns,
                c=cid,
            )
            if (
                not row
                and self.lease.kind == "INCIDENT"
                and ns.startswith("incident:")
                and "|" not in ns
            ):
                # The old root represented the Incident graph itself. Mount its chain under
                # the real child task namespace; the Main root always has a separate history.
                row = await db.one(
                    """SELECT * FROM ai_graph_checkpoint WHERE thread_id=:t AND ns='legacy'
                    AND (:c IS NULL OR cid=:c) ORDER BY cid DESC LIMIT 1""",
                    t=self.thread,
                    c=cid,
                )
                if row:
                    previous = await self.read(db, row)
                    old = previous.checkpoint.get("channel_values", {})
                    target = await db.require(
                        """SELECT i.id,i.server_id FROM ops_incident i JOIN ops_investigation_run r
                        ON i.id=r.incident_id WHERE r.id=:r""",
                        r=self.lease.key,
                    )
                    if (
                        old.get("incident_id", target["id"]) != target["id"]
                        or old.get("server_id", target["server_id"])
                        != target["server_id"]
                    ):
                        raise ValueError("Legacy target mismatch")
                    return previous._replace(
                        config=self.config(ns, row["cid"]),
                        parent_config=self.config(ns, row["parent_id"])
                        if row["parent_id"]
                        else None,
                    )
            if row:
                return await self.read(db, row)
            return None

    async def alist(self, config, *, filter=None, before=None, limit=None):
        ns, cid = self.unpack(config) if config else (None, None)
        if config and "checkpoint_ns" not in config["configurable"]:
            ns = None
        boundary = self.unpack(before)[1] if before else None
        async with self.locked() as db:
            rows = await db.all(
                """SELECT * FROM ai_graph_checkpoint WHERE thread_id=:t AND (:n IS NULL OR ns=:n)
              AND (:c IS NULL OR cid=:c) AND (:b IS NULL OR cid<:b) ORDER BY cid DESC""",
                t=self.thread,
                n=ns,
                c=cid,
                b=boundary,
            )
            result = []
            for row in rows:
                if limit is not None and len(result) >= limit:
                    break
                if (
                    not filter
                    or filter.items() <= json.loads(row["metadata_json"]).items()
                ):
                    result.append(await self.read(db, row))
        for item in result:
            yield item

    async def aput(self, config, checkpoint, metadata, new_versions):
        ns, parent = self.unpack(config)
        cid = checkpoint["id"]
        codec, blob = self.serde.dumps_typed(sanitize(checkpoint))
        async with self.locked() as db:
            await db.run(
                """INSERT INTO ai_graph_checkpoint(thread_id,ns,cid,parent_id,codec,body,metadata_json)
            VALUES(:t,:n,:c,:p,:k,:v,:m) ON DUPLICATE KEY UPDATE cid=cid""",
                t=self.thread,
                n=ns,
                c=cid,
                p=parent,
                k=codec,
                v=blob,
                m=encode(sanitize(metadata)),
            )
        return self.config(ns, cid)

    async def aput_writes(self, config, writes, task_id, task_path=""):
        ns, cid = self.unpack(config)
        async with self.locked() as db:
            for i, (channel, value) in enumerate(writes):
                idx = WRITES_IDX_MAP.get(channel, i)
                codec, blob = self.serde.dumps_typed(sanitize(value))
                conflict = "channel=:ch,codec=:k,body=:v" if idx < 0 else "idx=idx"
                await db.run(
                    """INSERT INTO ai_graph_write(thread_id,ns,cid,task_id,task_path,idx,channel,codec,body)
                    VALUES(:t,:n,:c,:a,:p,:i,:ch,:k,:v) ON DUPLICATE KEY UPDATE """
                    + conflict,
                    t=self.thread,
                    n=ns,
                    c=cid,
                    a=task_id,
                    p=task_path,
                    i=idx,
                    ch=channel,
                    k=codec,
                    v=blob,
                )

    async def adelete_thread(self, thread_id):
        if thread_id != self.thread:
            raise ValueError("Thread scope mismatch")
        async with self.locked() as db:
            await db.run(
                "DELETE FROM ai_graph_thread WHERE thread_id=:t AND user_id=:u",
                t=self.thread,
                u=self.lease.uid,
            )


async def import_legacy(db, run):
    """Import legacy snapshots into a reserved namespace. Never overwrite a new root."""
    row = await db.require(
        "SELECT * FROM ops_investigation_run WHERE id=:r FOR UPDATE", r=run
    )
    thread = f"incident:{run}"
    await db.run(
        """INSERT INTO ai_graph_thread(thread_id,kind,user_id,object_id,status) VALUES(:t,'INCIDENT',:u,:r,:s)
        ON DUPLICATE KEY UPDATE thread_id=thread_id""",
        t=thread,
        u=row["requested_by"],
        r=str(run),
        s=row["status"],
    )
    for item in await db.all(
        "SELECT * FROM ops_graph_checkpoint WHERE run_id=:r", r=run
    ):
        doc = json.loads(item["checkpoint_json"])
        if doc["id"] != item["checkpoint_id"]:
            raise ValueError("Legacy checkpoint ID mismatch")
        await db.run(
            """INSERT INTO ai_graph_checkpoint(thread_id,ns,cid,parent_id,codec,body,metadata_json)
          VALUES(:t,'legacy',:c,:p,'legacy-json',:b,:m) ON DUPLICATE KEY UPDATE cid=cid""",
            t=thread,
            c=doc["id"],
            p=item["parent_id"],
            b=encode(sanitize(doc)).encode(),
            m=encode(sanitize(json.loads(item["metadata_json"]))),
        )
    for w in await db.all("SELECT * FROM ops_graph_write WHERE run_id=:r", r=run):
        await db.run(
            """INSERT INTO ai_graph_write(thread_id,ns,cid,task_id,task_path,idx,channel,codec,body)
            VALUES(:t,'legacy',:c,:a,:p,:i,:ch,'legacy-json',:b) ON DUPLICATE KEY UPDATE idx=idx""",
            t=thread,
            c=w["checkpoint_id"],
            a=w["task_id"],
            p=w["task_path"],
            i=w["write_index"],
            ch=w["channel_name"],
            b=encode(sanitize(json.loads(w["value_json"]))).encode(),
        )
