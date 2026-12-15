# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
# http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Session result files: one CSV snapshot of the fetched rows per executed query."""

from __future__ import annotations

import csv
import json
from datetime import datetime
from pathlib import Path
from uuid import uuid4

from ask_metrics.config import AskMetricsConfig
from ask_metrics.constants import RESULT_DIR
from ask_metrics.executor import QueryResult


def snapshot(
    outputs_dir: Path | None, result: QueryResult, *, question: str, config: AskMetricsConfig
) -> dict[str, str] | None:
    """Snapshot an executed query's rows; a write failure is reported, not raised.

    Returns ``None`` when there is no output directory or the statement did not
    execute, ``{"query_id", "result_file"}`` when the file was written, and
    ``{"result_file_error"}`` when it could not be.
    """
    if outputs_dir is None or not result.executed:
        return None
    try:
        query_id, path = write_result_file(outputs_dir, result, question=question, config=config)
    except OSError as exc:
        return {"result_file_error": f"结果文件写入失败：{exc}"}
    return {"query_id": query_id, "result_file": str(path)}


def write_result_file(
    outputs_dir: Path, result: QueryResult, *, question: str, config: AskMetricsConfig
) -> tuple[str, Path]:
    """Write ``<outputs_dir>/ask-metrics/<query_id>.csv`` plus its meta; return (query_id, CSV path).

    The CSV holds every row the executor fetched, with raw cell values. The
    sidecar ``.meta.json`` records what produced the snapshot; like the
    ``nl2sql`` meta it carries no connection parameters.
    """
    directory = outputs_dir / RESULT_DIR
    directory.mkdir(parents=True, exist_ok=True)
    executed_at = datetime.now().astimezone()
    query_id = f"{executed_at:%Y%m%d-%H%M%S}-{uuid4().hex[:6]}"
    csv_path = directory / f"{query_id}.csv"
    with csv_path.open("w", encoding="utf-8", newline="") as file:
        writer = csv.writer(file)
        writer.writerow(result.columns)
        writer.writerows(result.rows)
    meta = {
        "query_id": query_id,
        "question": question,
        "sub_question": result.question,
        "sql": result.sql,
        "bind_params": list(result.bind_params),
        "db_id": config.db_id,
        "dialect": config.dialect.name,
        "engine": config.engine,
        "executed_at": executed_at.isoformat(timespec="seconds"),
        "columns": result.columns,
        "row_count": result.row_count,
        "total_known": result.total_known,
        "truncated": result.truncated,
        "file": csv_path.name,
    }
    meta_path = directory / f"{query_id}.meta.json"
    meta_path.write_text(
        json.dumps(meta, ensure_ascii=False, indent=2, default=str), encoding="utf-8"
    )
    return query_id, csv_path
