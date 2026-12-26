# dataops_probe_table — Tool Schema

> Source: `dataops` MCP Server (`servers/dataops_server.py`)
> This is a **reference excerpt** for LLM tool-spec. Read SKILL.md first for the
> "when to use / how to pick partition_filter" decision logic.

## Signature (DataOps MCP)

```
dataops_probe_table(
    table: str,
    columns: list[str] | None = None,
    partition_filter: str | None = None,
    sample_size: int = 5,           # clamped to [1, 50]
    timeout_sec: int = 60,          # clamped to [1, 300]
) -> dict
```

Always supply `columns`. The MCP signature allows omission, but a real probe requires a non-empty list of
single-segment column names — no `*`, no `db.tbl.col` prefixes.

## partition_filter whitelist (regex)

```
^\s*pt_d\s*=\s*'(?P<day>\d{8})'\s*$
```

Only the day partition `pt_d` is accepted. `pt_h` / `pt_i` (hour / minute
partitions) and any other partition column name are rejected.

Any deviation → `{"ok": False, "skipped": True, "reason": "invalid_partition_filter", ...}`.

## Return shape

Success:
```json
{
  "ok": true,
  "table": "db.tbl",
  "mock": false,
  "rows": [{"col1": "v1"}],
  "row_count": 1,
  "sql": "SELECT `col1` FROM db.tbl WHERE pt_d = '20261009' LIMIT 5",
  "partition_filter": "pt_d = '20261009'",
  "auto_partition_filter": "pt_d = '20261009'"
}
```

`row_count` is the number of **sampled rows returned** — NOT the table's real
row count. The tool never runs `SELECT count(*)`.

Skipped during preflight:
```json
{"ok": false, "skipped": true, "reason": "invalid_columns", "mock": false, "table": "db.tbl"}
```

Failed during execution:
```json
{"ok": false, "skipped": false, "mock": false, "reason": "dataops_error", "error": "execution failed"}
```

## reason codes

| reason | skipped | cause | fix |
|---|---|---|---|
| `invalid_table_name` | true | table empty or malformed | pass a fully qualified `db.tbl` with two valid identifiers |
| `invalid_columns` | true | `columns` missing/empty, not a list, or an element fails the whitelist (contains `.` or `*`) | fetch schema first, then pass explicit single-segment column names |
| `invalid_partition_filter` | true | string doesn't match regex, contains `$date`/OR/`;`, or date segment is semantically invalid | rewrite per SKILL.md §"partition_filter 规则" |
| `dataops_mock_no_real_data` | true | `dataops.mock=true` | do not retry, continue with metadata evidence |
| `dataops_disabled` | true | `dataops.enabled=false` | proceed without probing and disclose the skip |
| `dataops_not_configured` | true | no endpoint for the active environment | check the configured URL |
| `timed_out` | false | query timed out | review `error` and the timeout setting |
| `dataops_error` | false | backend execution failed | inspect `error` before retrying |
