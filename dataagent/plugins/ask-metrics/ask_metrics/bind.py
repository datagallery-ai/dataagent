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
"""Write the semantic layer's bind parameters into its parameterized SQL.

The semantic layer compiles SQL with ``?`` placeholders and returns the values
separately in ``bindParams``. The Data Gateway executes SQL text (an MCP read
tool accepts nothing else), so the plugin replaces each placeholder with a
literal of its value. The statement's structure is preserved: a value is
accepted only when it renders as one literal, and the inlined SQL must tokenize
exactly like the original with that literal in place of each placeholder.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Any

import sqlglot
from sqlglot import exp
from sqlglot.errors import SqlglotError
from sqlglot.tokens import Token, TokenType

_LITERAL_TYPES = frozenset({TokenType.STRING, TokenType.NUMBER, TokenType.TRUE, TokenType.FALSE})
_NEGATIVE_NUMBER = (TokenType.L_PAREN, TokenType.DASH, TokenType.NUMBER, TokenType.R_PAREN)


class BindError(ValueError):
    """The bind parameters cannot be written into the SQL as it stands."""


def render_literal(value: Any, dialect: str) -> str:
    """Render one bind parameter as a SQL literal for the SQLGlot ``dialect``."""
    if isinstance(value, bool):
        return "TRUE" if value else "FALSE"
    if isinstance(value, int):
        return _number(str(value))
    if isinstance(value, float):
        if not math.isfinite(value):
            raise BindError("绑定参数不是有限数值，无法写成 SQL 字面量")
        return _number(repr(value))
    if isinstance(value, str):
        # The dialect's generator owns string escaping: a quote is doubled, and
        # the backslash is escaped where the engine reads backslash escapes.
        return exp.Literal.string(value).sql(dialect=dialect)
    raise BindError(f"不支持的绑定参数类型：{type(value).__name__}")


def _number(text: str) -> str:
    """Parenthesize a negative literal so that it stays one value in any context."""
    return f"({text})" if text.startswith("-") else text


def inline_bind_params(sql: str, bind_params: Sequence[Any], *, dialect: str) -> str:
    """Return ``sql`` with each ``?`` replaced by a literal of the matching bind parameter.

    Only a ``?`` outside strings, quoted identifiers and comments is a
    placeholder. Raises :class:`BindError` when the placeholders and the
    parameters do not correspond one to one, when a parameter has no literal
    form, or when the result would not tokenize like the original statement.
    """
    tokenizer = sqlglot.Dialect.get_or_raise(dialect)
    tokens = _tokenize(tokenizer, sql)
    slots = [token for token in tokens if _is_placeholder(token)]
    if len(slots) != len(bind_params):
        raise BindError(
            f"SQL 中有 {len(slots)} 个 ? 占位符，语义层返回了 {len(bind_params)} 个绑定参数"
        )

    literals: list[str] = []
    literal_types: list[list[TokenType]] = []
    for value in bind_params:
        literal = render_literal(value, dialect)
        types = [token.token_type for token in _tokenize(tokenizer, literal)]
        is_literal = len(types) == 1 and types[0] in _LITERAL_TYPES
        if not is_literal and tuple(types) != _NEGATIVE_NUMBER:
            raise BindError("绑定参数未能写成单个 SQL 字面量")
        literals.append(literal)
        literal_types.append(types)

    # Replace from the end so that the offsets of the earlier slots stay valid.
    inlined = sql
    for token, literal in reversed(list(zip(slots, literals, strict=True))):
        inlined = inlined[: token.start] + literal + inlined[token.end + 1 :]

    expected: list[TokenType] = []
    slot_index = 0
    for token in tokens:
        if _is_placeholder(token):
            expected.extend(literal_types[slot_index])
            slot_index += 1
        else:
            expected.append(token.token_type)
    actual = [token.token_type for token in _tokenize(tokenizer, inlined)]
    if actual != expected:
        raise BindError("写入绑定参数后 SQL 的结构发生了变化")
    return inlined


def has_placeholder(sql: str, *, dialect: str) -> bool:
    """Whether ``sql`` has a ``?`` placeholder outside strings, quoted identifiers and comments.

    The Data Gateway binds no parameters, so SQL that still has one cannot run
    as written. SQL that cannot be tokenized reports none here; the read-only
    check that follows rejects it.
    """
    tokenizer = sqlglot.Dialect.get_or_raise(dialect)
    try:
        return any(_is_placeholder(token) for token in _tokenize(tokenizer, sql))
    except BindError:
        return False


def _tokenize(tokenizer: sqlglot.Dialect, sql: str) -> list[Token]:
    try:
        return tokenizer.tokenize(sql)
    except SqlglotError as exc:
        raise BindError(f"SQL 分词失败：{exc}") from exc


def _is_placeholder(token: Token) -> bool:
    return token.token_type == TokenType.PLACEHOLDER and token.text == "?"
