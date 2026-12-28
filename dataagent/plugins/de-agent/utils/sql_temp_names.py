# Licensed under the Apache License, Version 2.0 (the "License");
# you may not use this file except in compliance with the License.
# You may obtain a copy of the License at
#
#     http://www.apache.org/licenses/LICENSE-2.0
#
# Unless required by applicable law or agreed to in writing, software
# distributed under the License is distributed on an "AS IS" BASIS,
# WITHOUT WARRANTIES OR CONDITIONS OF ANY KIND, either express or implied.
# See the License for the specific language governing permissions and
# limitations under the License.
# ============================================================================
"""Derive scratch table names.

Both the submit side and the plan side must agree on the name of a scratch
table, so the rule lives here and nowhere else. A mismatch shows up as
"table not found", which is indistinguishable from a missing dependency edge
and very hard to diagnose.

This module holds no imports beyond the standard library so that both sides
can use it without pulling in the DataOps client.
"""

from __future__ import annotations

import re

#: Maximum length of a full scratch table name.
MAX_FULL_TABLE_LEN = 100

#: Scratch tables live in this namespace.
TEMP_TABLE_NAMESPACE = "adhoctemp"

#: Scratch table names look like ``adhoctemp.tmp_<user>_<date>_<table>``.
TEMP_TABLE_PATTERN = re.compile(r"^adhoctemp\.tmp_[A-Za-z0-9_]+$")


def sanitize_table_name(name: str) -> str:
    """Replace every non-alphanumeric character with an underscore.

    The cleanup gate only allows ``[A-Za-z0-9_]``, so the build side and the
    cleanup gate must use the same character set. An email-shaped exec user
    such as ``nezha@corp.com`` would otherwise leak into the table name and
    the gate would then refuse to clean the table up.
    """
    return re.sub(r"[^A-Za-z0-9_]", "_", name or "")


def last_identifier_segment(ref: str) -> str:
    """Return the table name of a possibly qualified reference.

    ``biads.ads_x`` -> ``ads_x``; ```biads`.`ads_x``` -> ``ads_x``.
    """
    parts = [part.strip() for part in (ref or "").split(".")]
    if not parts:
        return ""
    return parts[-1].strip().strip("`").strip()


def build_temp_table_name(
    original_table: str,
    user_account: str,
    today: str,
    table_suffix: str,
    namespace: str = "",
) -> str:
    """Build the scratch table name for one target table.

    The caller must pass a **bare** table name. Passing a qualified name
    triggers the underscore split below, which would truncate
    ``ads_user_profile_ds`` to ``ds``.

    ``namespace`` isolates one validation round from every other round. It is
    placed before the table name so truncation can never cut it off and two
    concurrent workspaces targeting the same table never share a scratch
    table. An empty namespace keeps the historical name shape.
    """
    sanitized = sanitize_table_name(original_table)
    if "." in original_table:
        sanitized = sanitized.split("_")[-1]
    head = f"{TEMP_TABLE_NAMESPACE}.tmp_"
    user = sanitize_table_name(user_account)
    today = sanitize_table_name(today)
    namespace = sanitize_table_name(namespace)[:16] if namespace else ""
    namespace_part = f"{namespace}_" if namespace else ""
    prefix = f"{head}{user}_{today}_{namespace_part}"
    suffix = sanitize_table_name(table_suffix) if table_suffix else ""
    tail = f"_{suffix}" if suffix else ""
    budget = MAX_FULL_TABLE_LEN - len(prefix) - len(tail)
    if budget >= 1:
        return f"{prefix}{sanitized[:budget]}{tail}"
    # The prefix and suffix alone leave no room for the table name. Shrink the
    # suffix first so at least one table character survives, then trim the
    # user segment of the prefix. The final slice keeps the name within the
    # limit even for pathological inputs.
    suffix_budget = MAX_FULL_TABLE_LEN - len(prefix) - 2
    if suffix and suffix_budget >= 0:
        suffix = suffix[:suffix_budget]
        tail = f"_{suffix}" if suffix else ""
    budget = MAX_FULL_TABLE_LEN - len(prefix) - len(tail)
    if budget < 1:
        fixed = f"_{today}_{namespace_part}"
        remaining = MAX_FULL_TABLE_LEN - len(head) - len(fixed) - 1 - len(tail)
        if remaining < 0:
            suffix_budget = MAX_FULL_TABLE_LEN - len(head) - len(fixed) - 2
            suffix = suffix[: max(0, suffix_budget)]
            tail = f"_{suffix}" if suffix else ""
            remaining = MAX_FULL_TABLE_LEN - len(head) - len(fixed) - 1 - len(tail)
        user = user[: max(0, remaining)]
        prefix = f"{head}{user}{fixed}"
        budget = MAX_FULL_TABLE_LEN - len(prefix) - len(tail)
    return f"{prefix}{sanitized[: max(1, budget)]}{tail}"[:MAX_FULL_TABLE_LEN]


def temp_table_name_for(
    ref: str,
    *,
    user_account: str,
    partition_date: str,
    table_suffix: str,
    namespace: str = "",
) -> str:
    """Build the scratch table name for a possibly qualified reference.

    This is the entry point every caller should use: it reduces the reference
    to its last segment first, so a qualified name cannot be truncated.
    """
    return build_temp_table_name(
        last_identifier_segment(ref),
        user_account,
        partition_date,
        table_suffix,
        namespace=namespace,
    )


def is_temp_table(name: str | None) -> bool:
    """Whether a name is a scratch table the submit side may create.

    The cleanup gate: only ``adhoctemp.tmp_*`` may be dropped.
    """
    return bool(TEMP_TABLE_PATTERN.match((name or "").strip().strip("`").strip()))
