"""Add independent graph storage and fencing without rewriting historical records."""

from alembic import op

revision = "v23"
down_revision = "v22"


def upgrade():
    op.execute(
        "ALTER TABLE ops_investigation_run ADD lease_generation BIGINT NOT NULL DEFAULT 0, ADD worker_id VARCHAR(128)"
    )
    op.execute("""CREATE TABLE ai_token_revocation (
      digest CHAR(64) PRIMARY KEY, expires_at DATETIME(6) NOT NULL, INDEX(expires_at))""")
    op.execute("""CREATE TABLE ai_graph_thread (
      thread_id VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin PRIMARY KEY,
      tool_calls INT NOT NULL DEFAULT 0,
      kind ENUM('CHAT','INCIDENT') NOT NULL,user_id BIGINT NOT NULL,
      object_id VARCHAR(80) NOT NULL,status VARCHAR(20) NOT NULL,
      updated_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6) ON UPDATE CURRENT_TIMESTAMP(6),
      FOREIGN KEY(user_id) REFERENCES sys_user(id), INDEX(status,updated_at))""")
    op.execute("""CREATE TABLE ai_graph_checkpoint (
      thread_id VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      ns VARCHAR(900) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      cid VARCHAR(64) CHARACTER SET ascii NOT NULL, parent_id VARCHAR(64),
      codec VARCHAR(32) NOT NULL, body MEDIUMBLOB NOT NULL, metadata_json JSON NOT NULL,
      PRIMARY KEY(thread_id,ns,cid), FOREIGN KEY(thread_id) REFERENCES ai_graph_thread(thread_id) ON DELETE CASCADE)""")
    op.execute("""CREATE TABLE ai_graph_write (
      thread_id VARCHAR(120) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      ns VARCHAR(900) CHARACTER SET ascii COLLATE ascii_bin NOT NULL,
      cid VARCHAR(64) CHARACTER SET ascii NOT NULL,task_id VARCHAR(128) NOT NULL,
      task_path TEXT NOT NULL,idx INT NOT NULL,channel VARCHAR(255) NOT NULL,codec VARCHAR(32) NOT NULL,body MEDIUMBLOB NOT NULL,
      PRIMARY KEY(thread_id,ns,cid,task_id,idx),FOREIGN KEY(thread_id) REFERENCES ai_graph_thread(thread_id) ON DELETE CASCADE)""")


def downgrade():
    raise RuntimeError("Stop all Python writers and retain v23 for recovery")
