"""Pure SQL rewriting for DataOps trial/quality runs.

Everything here is deterministic and side-effect free: temp-table naming,
target/partition replacement, ``pt_d`` range collapsing, INSERT ``LIMIT``
truncation, CTE flattening and temp-table cleanup helpers.  The DataOps client
calls these; tests can exercise them without a network.

Rewrites are deliberately conservative: when a shape is not recognised the
original SQL is returned unchanged.  Submitting a slightly slower query is
always better than submitting a broken one.
"""

from __future__ import annotations

import logging
import re
from datetime import date, timedelta

import sqlglot
from sqlglot import exp

logger = logging.getLogger(__name__)

DEFAULT_TRIAL_ROW_LIMIT = 10_000
MAX_TRIAL_ROW_LIMIT = 1_000_000
CTE_STATIC_DIALECT = "hive"
MAX_FULL_TABLE_LEN = 100

_INSERT_RE = re.compile(r"\binsert\s+(?:overwrite\s+|into\s+)?(?:table\s+)?", re.IGNORECASE)
_CREATE_RE = re.compile(r"\bcreate\s+(?:external\s+)?table\b", re.IGNORECASE)
_ADHOC_TEMP_TABLE_RE = re.compile(r"^adhoctemp\.tmp_[A-Za-z0-9_]+$")

_IDENT_REF = r"`?\w[\w\-]*`?"
_DOTTED_REF = rf"{_IDENT_REF}(?:\s*\.\s*{_IDENT_REF})*"
_CREATE_REF_PATTERN = (
    rf"CREATE\s+(?:EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?(?P<ref>{_DOTTED_REF})"
)
_INSERT_REF_PATTERN = (
    rf"INSERT\s+(?:OVERWRITE|INTO)\s+(?:EXTERNAL\s+)?(?:TABLE\s+)?(?P<ref>{_DOTTED_REF})"
)

_TARGET_RE = re.compile(
    r"(?P<prefix>(?:CREATE\s+(?:EXTERNAL\s+)?TABLE(?:\s+IF\s+NOT\s+EXISTS)?|"
    r"INSERT\s+(?:OVERWRITE|INTO)\s+(?:TABLE\s+)?|ALTER\s+TABLE)\s*)"
    r"`?(?P<table>[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z_][A-Za-z0-9_]*)`?",
    re.IGNORECASE,
)
_PARTITION_RE = re.compile(
    r"(?P<col>pt_d)\s*=\s*'(?P<value>\$\{[^}]+\}|\$[A-Za-z_][A-Za-z0-9_]*|\d{8})'",
    re.IGNORECASE,
)
_PLACEHOLDER_RE = re.compile(r"\$\{(?:date|pt_d)\}|\$(?:date|pt_d)\b", re.IGNORECASE)
_RANGE_PARTITION_RE = re.compile(
    r"(?P<col>\bpt_d\b)\s*(?P<op><=|>=|<|>|=)\s*'(?P<val>[^']*)'",
    re.IGNORECASE,
)
_MACRO_OFFSET_RE = re.compile(r"^\$\{\s*[A-Za-z_]\w*\s*,\s*(-?\d+)\s*(?:,|\})")
_INSERT_ALIAS_RE = re.compile(r"\bAS\s+`?([A-Za-z_][A-Za-z0-9_]*)`?", re.IGNORECASE)


def sanitize_table_name(name: str) -> str:
    """Collapse every non-alphanumeric character to ``_``.

    The cleanup gate uses the same charset, so a sanitized name can always be
    recognised (and dropped) later.
    """
    return re.sub(r"[^A-Za-z0-9_]", "_", name or "")


def safe_segment(value: str) -> str:
    return sanitize_table_name(str(value or "").strip()) or "de_agent"


def temp_table_name(
    schema: str,
    target_table: str,
    partition_date: str,
    user: str = "de_agent",
    suffix: str = "",
) -> str:
    """Build ``schema.tmp_<user>_<date>_<table>[_<suffix>]`` (max 100 chars)."""
    base = target_table.rsplit(".", 1)[-1]
    safe = sanitize_table_name(base)
    prefix = f"{schema}.tmp_{safe_segment(user)}_{partition_date}_"
    tail = f"_{sanitize_table_name(suffix)}" if suffix else ""
    max_suffix = MAX_FULL_TABLE_LEN - len(prefix) - len(tail)
    if max_suffix > 0 and len(safe) > max_suffix:
        safe = safe[:max_suffix]
    return f"{prefix}{safe}{tail}"


def get_temp_table_name(
    original_table: str, user_account: str, today: str, table_suffix: str = ""
) -> str:
    """External-compatible temp name builder (used by the full rewriter)."""
    sanitized = sanitize_table_name(original_table)
    if "." in original_table:
        sanitized = sanitized.split("_")[-1]
    prefix = f"adhoctemp.tmp_{sanitize_table_name(user_account)}_{today}_"
    max_suffix = MAX_FULL_TABLE_LEN - len(prefix)
    if max_suffix > 0 and len(sanitized) > max_suffix:
        sanitized = sanitized[:max_suffix]
    suffix = sanitize_table_name(table_suffix) if table_suffix else ""
    return f"{prefix}{sanitized}" if not suffix else f"{prefix}{sanitized}_{suffix}"


def is_adhoctemp_temp_table(name: str | None) -> bool:
    """Safety gate: only ``adhoctemp.tmp_*`` may be dropped."""
    if not name:
        return False
    return bool(_ADHOC_TEMP_TABLE_RE.match(name.strip().strip("`").strip()))


def strip_sql_comments(sql: str) -> str:
    """Remove comments while preserving offsets and string literals.

    A ``--`` inside a string literal is not a comment, so this scans
    character-by-character and tracks single-quote state (including ``\\'``
    and doubled ``''`` escapes).
    """
    if not sql:
        return ""

    out: list[str] = []
    i = 0
    n = len(sql)
    in_string = False
    while i < n:
        ch = sql[i]
        if in_string:
            if ch == "\\" and i + 1 < n:
                out.append(ch)
                out.append(sql[i + 1])
                i += 2
                continue
            if ch == "'":
                if i + 1 < n and sql[i + 1] == "'":
                    out.append(ch)
                    out.append(sql[i + 1])
                    i += 2
                    continue
                out.append(ch)
                in_string = False
                i += 1
                continue
            out.append(ch)
            i += 1
            continue

        if ch == "'":
            in_string = True
            out.append(ch)
            i += 1
            continue
        if ch == "-" and i + 1 < n and sql[i + 1] == "-":
            j = sql.find("\n", i)
            j = n if j == -1 else j
            out.append(" " * (j - i))
            i = j
            continue
        if ch == "/" and i + 1 < n and sql[i + 1] == "*":
            j = sql.find("*/", i + 2)
            j = n if j == -1 else j + 2
            out.append(" " * (j - i))
            i = j
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def is_create_sql(sql: str) -> bool:
    return bool(_CREATE_RE.search(strip_sql_comments(sql)))


def is_insert_sql(sql: str) -> bool:
    return bool(_INSERT_RE.search(strip_sql_comments(sql)))


def replace_target(sql: str, new_table: str) -> str:
    """Replace the first CREATE/INSERT/ALTER target with ``new_table``."""
    return _TARGET_RE.sub(lambda match: f"{match.group('prefix')}{new_table}", sql or "", count=1)


def replace_partition(sql: str, partition_col: str, partition_date: str) -> str:
    """Replace ``pt_d = '<placeholder>'`` and bare ``$date`` placeholders."""
    text = _PARTITION_RE.sub(f"{partition_col} = '{partition_date}'", sql or "")
    return _PLACEHOLDER_RE.sub(partition_date, text)


def _last_identifier_segment(ref: str) -> str:
    parts = [part.strip() for part in (ref or "").split(".")]
    if not parts:
        return ""
    return parts[-1].strip().strip("`").strip()


def _find_matching_paren(text: str, start: int) -> int:
    depth = 1
    i = start
    while i < len(text) and depth > 0:
        ch = text[i]
        if ch == "'":
            i += 1
            while i < len(text) and text[i] != "'":
                i += 2 if text[i] == "\\" else 1
            i += 1
        elif ch == "(":
            depth += 1
            i += 1
        elif ch == ")":
            depth -= 1
            if depth == 0:
                return i
            i += 1
        else:
            i += 1
    return i


def rewrite_target_table(
    sql: str,
    user_account: str,
    table_suffix: str = "",
    partition_date: str | None = None,
) -> str:
    """Rewrite CREATE/INSERT targets to ``adhoctemp.tmp_*`` and resolve ``$date``.

    Handles backtick-quoted and schema-qualified references.  ``CREATE
    EXTERNAL`` is downgraded to a managed table, preserving ``IF NOT EXISTS``.
    """
    if not partition_date:
        partition_date = partition_date_for_validation()

    sql = re.sub(
        r"(\w+)\s*=\s*'\$date'",
        lambda m: f"{m.group(1)} = '{partition_date}'",
        sql,
        flags=re.IGNORECASE,
    )
    sql = re.sub(
        r"(\w+)\s*=\s*'\$\{date\}'",
        lambda m: f"{m.group(1)} = '{partition_date}'",
        sql,
        flags=re.IGNORECASE,
    )

    def replace_create(match: re.Match) -> str:
        full = match.group(0)
        create_match = re.search(_CREATE_REF_PATTERN, full, re.IGNORECASE)
        if not create_match:
            return full
        has_if_not_exists = bool(
            re.search(r"IF\s+NOT\s+EXISTS", full[: create_match.end()], re.IGNORECASE)
        )
        table_name = _last_identifier_segment(create_match.group("ref"))
        if not table_name:
            return full
        temp_table = get_temp_table_name(table_name, user_account, partition_date, table_suffix)
        paren_start = full.find("(", create_match.end())
        if paren_start == -1:
            return full
        paren_end = _find_matching_paren(full, paren_start)
        content = full[paren_start : paren_end + 1]
        if_not_exists = " IF NOT EXISTS" if has_if_not_exists else ""
        return f"CREATE TABLE{if_not_exists} {temp_table}{content}"

    def replace_insert(match: re.Match) -> str:
        full = re.sub(r"\bEXTERNAL\b", "", match.group(0), flags=re.IGNORECASE).strip()
        insert_match = re.search(_INSERT_REF_PATTERN, full, re.IGNORECASE)
        if not insert_match:
            return full
        table_name = _last_identifier_segment(insert_match.group("ref"))
        if not table_name:
            return full
        temp_table = get_temp_table_name(table_name, user_account, partition_date, table_suffix)
        return full.replace(insert_match.group("ref"), temp_table, 1)

    result = re.sub(
        r"CREATE\s+(?:EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?[^\s(]+\s*\([^)]*\)",
        replace_create,
        sql,
        flags=re.IGNORECASE | re.DOTALL,
    )
    result = re.sub(
        rf"INSERT\s+(?:OVERWRITE|INTO)\s+(?:EXTERNAL\s+)?(?:TABLE\s+)?{_DOTTED_REF}",
        replace_insert,
        result,
        flags=re.IGNORECASE,
    )
    return result


def partition_date_for_validation() -> str:
    """Syntax-validation chain: one year ahead."""
    return f"{date.today() + timedelta(days=365):%Y%m%d}"


def partition_date_for_quality(offset_days: int = 7) -> str:
    """Quality-check chain: one week back (data has landed and stabilised)."""
    return f"{date.today() - timedelta(days=offset_days):%Y%m%d}"


def shift_days(value: str, days: int) -> str:
    try:
        return (
            date(int(value[:4]), int(value[4:6]), int(value[6:8])) + timedelta(days=days)
        ).strftime("%Y%m%d")
    except (ValueError, IndexError):
        return value


def looks_like_partition_date(value: str) -> bool:
    text = (value or "").strip()
    if len(text) < 8 or not text[:8].isdigit():
        return False
    try:
        date(int(text[:4]), int(text[4:6]), int(text[6:8]))
    except ValueError:
        return False
    return True


def resolve_scheduler_macro(value: str, partition_date: str) -> str:
    """Resolve ``$date`` / ``${start_time,-N,yyyyMMdd}`` to a real date.

    DataOps does not expand these placeholders; submitting them compares string
    literals and filters the source table to an empty set.
    """
    token = (value or "").strip().strip("'\"").strip()
    if not token:
        return ""
    lowered = token.lower()
    if lowered in ("$date", "${date}"):
        return partition_date
    if lowered == "$last_seven_day":
        return shift_days(partition_date, -7)
    offset_match = _MACRO_OFFSET_RE.match(token)
    if offset_match:
        return shift_days(partition_date, int(offset_match.group(1)))
    return ""


def collapse_pt_d_range(sql: str, partition_date: str) -> str:
    """Collapse ``pt_d`` range predicates to a single ``= '<day>'``.

    The quality chain only cares what the output looks like, not the width of
    the time window.  The upper bound wins; ``<`` shifts one day back.  When
    only a lower bound exists, use it.  Non-range predicates are untouched.
    """
    if not sql or "pt_d" not in sql:
        return sql
    matches = list(_RANGE_PARTITION_RE.finditer(sql))
    if not matches:
        return sql

    target: str | None = None
    upper: str | None = None
    upper_is_exclusive = False
    lower: str | None = None
    for match in matches:
        op = match.group("op")
        if op == "=":
            continue
        value = match.group("val").strip()
        resolved = resolve_scheduler_macro(value, partition_date) if value else ""
        if not resolved:
            resolved = value if looks_like_partition_date(value) else ""
        if not resolved:
            continue
        if op in ("<=", "<"):
            if upper is None:
                upper = resolved
                upper_is_exclusive = op == "<"
        elif op in (">=", ">"):
            lower = resolved if lower is None else lower

    if upper is not None:
        target = shift_days(upper, -1) if upper_is_exclusive else upper
    elif lower is not None:
        target = lower
    if target is None:
        return sql

    def _replace(match: re.Match) -> str:
        if match.group("op") == "=":
            return match.group(0)
        return f"{match.group('col')} = '{target}'"

    result = _RANGE_PARTITION_RE.sub(_replace, sql)
    result = re.sub(
        rf"(\bpt_d\s*=\s*'{re.escape(target)}')"
        rf"(\s+AND\s+\bpt_d\s*=\s*'{re.escape(target)}')+",
        r"\1",
        result,
        flags=re.IGNORECASE,
    )
    return result


def clamp_row_limit(limit: object, default: int = DEFAULT_TRIAL_ROW_LIMIT) -> int:
    try:
        value = int(limit)  # type: ignore[arg-type]
    except (TypeError, ValueError):
        return default
    if value <= 0:
        return default
    return min(value, MAX_TRIAL_ROW_LIMIT)


def _scan_sql_tokens(sql: str) -> list[tuple[int, int, int, str]]:
    """Tokenize SQL into ``(start, end, depth, UPPER_WORD)`` tuples."""
    tokens: list[tuple[int, int, int, str]] = []
    i = 0
    n = len(sql)
    depth = 0
    while i < n:
        ch = sql[i]
        if sql.startswith("--", i):
            newline = sql.find("\n", i)
            i = n if newline == -1 else newline + 1
            continue
        if sql.startswith("/*", i):
            close = sql.find("*/", i + 2)
            i = n if close == -1 else close + 2
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            j = i + 1
            while j < n:
                if sql[j] == "\\" and quote != "`":
                    j += 2
                    continue
                if sql[j] == quote:
                    if j + 1 < n and sql[j + 1] == quote:
                        j += 2
                        continue
                    break
                j += 1
            end = min(j + 1, n)
            tokens.append((i, end, depth, ""))
            i = end
            continue
        if ch == "(":
            depth += 1
            tokens.append((i, i + 1, depth, ""))
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            tokens.append((i, i + 1, depth, ""))
            i += 1
            continue
        if ch.isspace():
            i += 1
            continue
        if ch == ";":
            tokens.append((i, i + 1, depth, ";"))
            i += 1
            continue
        if ch.isalpha() or ch == "_":
            j = i
            while j < n and (sql[j].isalnum() or sql[j] in "_$"):
                j += 1
            tokens.append((i, j, depth, sql[i:j].upper()))
            i = j
            continue
        tokens.append((i, i + 1, depth, ""))
        i += 1
    return tokens


def _is_keyword_token(
    sql: str,
    token: tuple[int, int, int, str],
    tokens: list[tuple[int, int, int, str]],
    index: int,
) -> bool:
    start, end, _depth, word = token
    if not word:
        return False
    if start > 0 and sql[start - 1] == ".":
        return False
    j = end
    while j < len(sql) and sql[j].isspace():
        j += 1
    if j < len(sql) and sql[j] == "(":
        return False
    if start > 0 and (sql[start - 1].isalnum() or sql[start - 1] == "_"):
        return False
    if index > 0:
        prev_start, prev_end, _pd, _pw = tokens[index - 1]
        if prev_end == start and sql[prev_start:prev_end] == ".":
            return False
    return True


def limit_insert_rows(sql: str, limit: int) -> str:
    """Insert a top-level ``LIMIT N`` at the end of an INSERT query.

    Pure text insertion — the rest of the SQL is byte-for-byte unchanged.
    Returns the original SQL when the shape is not safely recognisable
    (non-INSERT, ``INSERT ... VALUES``, an existing top-level LIMIT, or a
    tokenizer failure).
    """
    if limit <= 0 or not sql or not sql.strip():
        return sql
    try:
        tokens = _scan_sql_tokens(sql)
    except Exception as exc:  # noqa: BLE001
        logger.warning("[limit_insert_rows] tokenize failed; skipping: %s", exc)
        return sql

    insert_idx: int | None = None
    for idx, token in enumerate(tokens):
        if token[2] == 0 and token[3] == "INSERT" and _is_keyword_token(sql, token, tokens, idx):
            insert_idx = idx
            break
    if insert_idx is None:
        return sql

    select_idx: int | None = None
    for idx in range(insert_idx + 1, len(tokens)):
        token = tokens[idx]
        if token[2] == 0 and token[3] == "SELECT" and _is_keyword_token(sql, token, tokens, idx):
            select_idx = idx
            break
    if select_idx is None:
        return sql

    for idx in range(select_idx + 1, len(tokens)):
        token = tokens[idx]
        if token[2] == 0 and token[3] == "LIMIT" and _is_keyword_token(sql, token, tokens, idx):
            return sql

    stmt_end = len(sql)
    for idx in range(select_idx + 1, len(tokens)):
        start, _end, depth, word = tokens[idx]
        if depth == 0 and word == ";":
            stmt_end = start
            break

    insert_at: int | None = None
    for idx in range(insert_idx, len(tokens)):
        start, end, _depth, _word = tokens[idx]
        if start >= stmt_end:
            break
        insert_at = end
    if insert_at is None:
        return sql
    return sql[:insert_at] + f" LIMIT {limit}" + sql[insert_at:]


def create_as_internal_table(ddl_sql: str) -> str:
    """DataOps AdHoc forbids external tables; use a managed temp table."""
    return re.sub(
        r"\bCREATE\s+EXTERNAL\s+TABLE\b",
        "CREATE TABLE",
        ddl_sql or "",
        flags=re.IGNORECASE,
    )


def drop_sql(table: str) -> str:
    if not _ADHOC_TEMP_TABLE_RE.fullmatch(table):
        raise ValueError("refuse to drop non-scratch table")
    return f"DROP TABLE IF EXISTS {table}"


def build_drop_sql(
    original_sql: str,
    user_account: str,
    table_suffix: str = "",
    partition_date: str | None = None,
) -> str | None:
    """Build a DROP for the rewritten CREATE target, gated to adhoctemp."""
    rewritten = rewrite_target_table(
        strip_sql_comments(original_sql), user_account, table_suffix, partition_date
    )
    match = re.search(
        r"CREATE\s+(?:EXTERNAL\s+)?TABLE\s+(?:IF\s+NOT\s+EXISTS\s+)?([\w.`_-]+)",
        rewritten,
        re.IGNORECASE,
    )
    if not match:
        return None
    temp_table = match.group(1).strip().strip("`").strip("'").strip('"')
    if not temp_table or not is_adhoctemp_temp_table(temp_table):
        return None
    return drop_sql(temp_table)


def extract_target(sql: str) -> str | None:
    """Extract the first ``db.table`` target from CREATE/INSERT/ALTER."""
    match = _TARGET_RE.search(sql or "")
    return match.group("table") if match else None


def extract_insert_target_table(sql: str) -> str | None:
    """Read-only parse of an INSERT target (no rewriting)."""
    if not sql:
        return None
    try:
        return write_target(sql, exp.Insert)
    except (ValueError, sqlglot.errors.SqlglotError):
        return None


def extract_insert_partition_filter(sql: str) -> str:
    """Extract a literal day partition from an INSERT (normalized to ``pt_d``)."""
    if not sql:
        return ""
    text = re.sub(r"/\*.*?\*/", " ", sql, flags=re.DOTALL)
    for col_pattern in (r"pt_d", r"pt", r"pt_\w+"):
        match = re.search(rf"\b({col_pattern})\s*=\s*'(\d{{8,12}})'", text, re.IGNORECASE)
        if not match:
            continue
        if not match.group(1).lower().startswith("pt"):
            return ""
        return f"pt_d = '{match.group(2)[:8]}'"
    return ""


def split_top_level_commas(text: str) -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    quote: str | None = None
    for ch in text:
        if quote is not None:
            buf.append(ch)
            if ch == quote:
                quote = None
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            buf.append(ch)
            continue
        if ch == "(":
            depth += 1
        elif ch == ")":
            depth = max(0, depth - 1)
        elif ch == "," and depth == 0:
            parts.append("".join(buf))
            buf = []
            continue
        buf.append(ch)
    parts.append("".join(buf))
    return parts


def select_projection(sql: str) -> str | None:
    """Return the text between the first ``SELECT`` and the top-level ``FROM``."""
    match = re.search(r"\bSELECT\b", sql, re.IGNORECASE)
    if not match:
        return None
    start = match.end()
    depth = 0
    quote: str | None = None
    i = start
    n = len(sql)
    while i < n:
        ch = sql[i]
        if quote is not None:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote:
                quote = None
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote = ch
            i += 1
            continue
        if ch == "(":
            depth += 1
            i += 1
            continue
        if ch == ")":
            depth = max(0, depth - 1)
            i += 1
            continue
        if depth == 0 and sql[i : i + 4].upper() == "FROM":
            after = sql[i + 4 : i + 5]
            if not after or not (after.isalnum() or after == "_"):
                return sql[start:i].strip()
        i += 1
    return None


def extract_fields_from_insert_sql(
    sql: str, exclude_fields: frozenset[str] = frozenset()
) -> list[str]:
    """Parse output column names from an ``INSERT ... SELECT`` projection.

    Fields come from the INSERT's own SELECT (not a CTE's), so they are the
    columns that actually land in the temp table.  Constants and alias-less
    expressions are skipped.
    """
    if not sql:
        return []
    text = sql.rstrip("; \t\r\n")
    insert_match = re.search(r"\bINSERT\b", text, re.IGNORECASE)
    tail = text[insert_match.end() :] if insert_match else text
    select_list = select_projection(tail)
    if not select_list:
        return []

    fields: list[str] = []
    seen: set[str] = set()
    excluded = {name.lower() for name in exclude_fields}
    identifier_re = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
    literal_re = re.compile(
        r"^(?:[-+]?\d+(?:\.\d+)?|'(?:[^']|'')*'|\"(?:[^\"]|\"\")*\"|NULL|TRUE|FALSE)$",
        re.IGNORECASE,
    )
    for part in split_top_level_commas(select_list):
        name = None
        as_match = re.search(r"\bAS\s+([A-Za-z_][A-Za-z0-9_]*)\s*$", part, re.IGNORECASE)
        if as_match:
            before_as = re.sub(
                r"\bAS\s+[A-Za-z_][A-Za-z0-9_]*\s*$", "", part, flags=re.IGNORECASE
            ).strip()
            if literal_re.match(before_as):
                continue
            name = as_match.group(1)
        else:
            tokens = part.split()
            if len(tokens) == 1 and identifier_re.match(tokens[0]):
                name = tokens[0]
            elif (
                len(tokens) == 2
                and identifier_re.match(tokens[0])
                and identifier_re.match(tokens[1])
            ):
                name = tokens[1]
            else:
                continue
        if not name or name in seen or name.lower() in excluded:
            continue
        seen.add(name)
        fields.append(name)
    return fields


def insert_aliases(sql: str) -> list[str]:
    aliases = _INSERT_ALIAS_RE.findall(sql or "")
    return list(dict.fromkeys(alias for alias in aliases if alias))


def _parse_sql_ast(sql: str) -> exp.Expression | None:
    for dialect in (CTE_STATIC_DIALECT, None):
        try:
            if dialect is None:
                return sqlglot.parse_one(sql)
            return sqlglot.parse_one(sql, read=dialect)
        except Exception as exc:  # noqa: BLE001
            logger.debug("[expand_ctes_static] parse failed (dialect=%r): %r", dialect, exc)
    return None


def cte_names(sql: str) -> tuple[str, ...]:
    expression = _parse_sql_ast(sql)
    if expression is None:
        return ()
    names: list[str] = []
    for with_clause in expression.find_all(exp.With):
        for cte in with_clause.expressions:
            alias = cte.alias_or_name
            if alias and alias not in names:
                names.append(alias)
    return tuple(names)


def has_cte(sql: str) -> bool:
    expression = _parse_sql_ast(sql)
    if expression is None:
        return False
    return any(expression.find_all(exp.With))


def _replace_table_refs(node: exp.Expression, alias: str, inner: exp.Expression) -> bool:
    replaced = False
    for table in list(node.find_all(exp.Table)):
        if table.name.lower() != alias.lower():
            continue
        alias_name = table.alias or alias
        subquery = exp.Subquery(
            this=inner.copy(),
            alias=exp.TableAlias(this=exp.to_identifier(alias_name)),
        )
        table.replace(subquery)
        replaced = True
    return replaced


def _references_any_table(node: exp.Expression, aliases: set[str]) -> bool:
    lowered = {alias.lower() for alias in aliases}
    return any(table.name.lower() in lowered for table in node.find_all(exp.Table))


def _inline_with_clause(with_clause: exp.With) -> exp.Expression | None:
    ctes = list(with_clause.expressions)
    if not ctes:
        return None

    definitions: dict[str, exp.Expression] = {}
    for cte in ctes:
        alias = cte.alias_or_name
        if not alias:
            return None
        body = cte.this
        inner = body.this if isinstance(body, exp.Subquery) else body
        if not isinstance(inner, exp.Select):
            return None
        definitions[alias] = inner

    host = with_clause.parent
    if host is None:
        return None

    removed = False
    for arg_name in ("with_", "with"):
        if host.args.get(arg_name) is not None:
            host.set(arg_name, None)
            removed = True
    if not removed:
        return None

    pending = dict(definitions)
    guard = 0
    while pending:
        guard += 1
        if guard > len(definitions) + 2:
            return None
        ready = [
            alias
            for alias, inner in pending.items()
            if not _references_any_table(inner, set(pending) - {alias})
        ]
        if not ready:
            return None
        alias = ready[0]
        inner = pending.pop(alias)
        _replace_table_refs(host, alias, inner)
        for remaining_inner in pending.values():
            _replace_table_refs(remaining_inner, alias, inner)
    return host


def _expand_with_clauses(expression: exp.Expression) -> exp.Expression | None:
    root = expression.copy()
    for _ in range(10):
        with_clauses = list(root.find_all(exp.With))
        if not with_clauses:
            break
        target = max(
            with_clauses,
            key=lambda node: len(list(node.find_all(exp.Select))),
        )
        inlined = _inline_with_clause(target)
        if inlined is None:
            return None
        root = inlined
    if list(root.find_all(exp.With)):
        return None
    return root


def expand_ctes_static(sql: str) -> str:
    """Inline ``WITH ... AS (...)`` into derived tables (no model call).

    Returns the original SQL when there is no CTE, parsing fails, or expansion
    is unsafe.
    """
    text = str(sql or "")
    if not text.strip():
        return text
    expression = _parse_sql_ast(text)
    if expression is None:
        return text
    if not any(expression.find_all(exp.With)):
        return text
    try:
        expanded = _expand_with_clauses(expression)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[expand_ctes_static] expansion failed (%r); keeping original", exc)
        return text
    if expanded is None:
        return text
    try:
        return expanded.sql(pretty=False)
    except Exception as exc:  # noqa: BLE001
        logger.debug("[expand_ctes_static] serialization failed (%r); keeping original", exc)
        return text


def write_target(sql, kind):
    """Require one Hive statement with a concrete target before any submission."""
    trees = [
        s
        for s in sqlglot.parse(sql, read="hive")
        if s is not None and not isinstance(s, exp.Semicolon)
    ]
    if len(trees) != 1 or not isinstance(trees[0], kind):
        raise ValueError("expected a single CREATE TABLE or INSERT")
    tree = trees[0]
    if kind is exp.Create and (tree.kind != "TABLE" or tree.find(exp.LocationProperty)):
        raise ValueError("scratch DDL cannot set a location")
    target = tree.this
    if isinstance(target, exp.Schema):
        target = target.this
    if not isinstance(target, exp.Table) or not target.name:
        raise ValueError("missing write target")
    if any(
        node is not tree
        for node in tree.find_all(
            exp.Insert, exp.Create, exp.Drop, exp.Delete, exp.Update, exp.Merge, exp.Command
        )
    ):
        raise ValueError("multiple writes")
    return ".".join(x.name for x in target.parts).lower()


def scratch_pair(ddl, dml, expected, temp):
    if not is_adhoctemp_temp_table(temp):
        raise ValueError("not an adhoctemp scratch table")
    results = []
    names = {expected.replace(chr(96), "").lower()}
    for sql, pattern, kind in [
        (ddl, _CREATE_REF_PATTERN, exp.Create),
        (dml, _INSERT_REF_PATTERN, exp.Insert),
    ]:
        names.add(write_target(sql, kind))
        changed = re.sub(
            pattern, lambda m: m[0][: m.start("ref") - m.start()] + temp, sql, count=1, flags=re.I
        )
        if write_target(changed, kind) != temp.lower():
            raise ValueError("unverified scratch target")
        results.append(changed)
    if len({n.split(".")[-1] for n in names}) != 1 or len({n for n in names if "." in n}) > 1:
        raise ValueError("DDL/DML and requested table differ")
    return results


def static_partition(sql):
    part = sqlglot.parse_one(sql, read="hive").find(exp.Partition)
    if not part:
        return ""
    return " AND ".join(
        v.sql(dialect="hive")
        for v in part.expressions
        if isinstance(v, exp.EQ)
        and isinstance(v.expression, exp.Literal)
        and isinstance(v.this, exp.Column)
    )
