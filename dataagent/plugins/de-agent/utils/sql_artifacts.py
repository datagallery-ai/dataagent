"""SQL delivery filenames shared by the completion and delivery guards."""

import re
from pathlib import Path
from typing import Literal

_DDL = re.compile(r"(?:create|alter)_(.+)\.sql", re.IGNORECASE)
_DML = re.compile(r"(?:insert|modified_insert)_(.+)\.sql", re.IGNORECASE)


def classify_sql_artifact(path: Path) -> tuple[Literal["ddl", "dml"], str] | None:
    """Return the SQL role and the filename suffix used to pair scripts by table."""
    if match := _DDL.fullmatch(path.name):
        return "ddl", match[1]
    if match := _DML.fullmatch(path.name):
        return "dml", match[1]
    return None
