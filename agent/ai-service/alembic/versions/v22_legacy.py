"""The existing SQL corpus is used only to initialize an empty database."""

import re
from pathlib import Path

from alembic import op
from sqlalchemy import inspect

revision = "v22"
down_revision = None


def upgrade():
    connection = op.get_bind()
    if set(inspect(connection).get_table_names()) - {"alembic_version"}:
        raise RuntimeError(
            "Non-empty schema: verify the Flyway baseline and stamp v22 first"
        )
    folder = Path(__file__).resolve().parents[4] / "src/main/resources/db/migration"
    scripts = sorted(
        folder.glob("V*__*.sql"), key=lambda p: int(p.name[1:].split("_")[0])
    )
    if [int(p.name[1:].split("_")[0]) for p in scripts] != [
        i for i in range(1, 23) if i != 18
    ]:
        raise RuntimeError("Missing or unexpected Flyway script")
    for script in scripts:
        sql = re.sub(r"(?m)^\s*--.*$", "", script.read_text(encoding="utf-8-sig"))
        for statement in sql.split(";"):
            if statement.strip():
                connection.exec_driver_sql(statement.strip().replace("%", "%%"))


def downgrade():
    raise RuntimeError("Existing platform tables are retained")
