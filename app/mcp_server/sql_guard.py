import re
from typing import NamedTuple

FORBIDDEN_KEYWORDS = frozenset(
    {
        "INSERT",
        "UPDATE",
        "DELETE",
        "DROP",
        "ALTER",
        "TRUNCATE",
        "CREATE",
        "GRANT",
        "REVOKE",
        "COPY",
        "EXECUTE",
        "CALL",
        "SET",
    }
)

_DOLLAR_QUOTE_RE = re.compile(r"\$(?:[A-Za-z_][A-Za-z0-9_]*)?\$")
_WORD_RE = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_NUMBER_RE = re.compile(r"[0-9]+")


class SQLValidationError(ValueError):
    """Raised when a SQL query fails read-only safety validation."""


class _Token(NamedTuple):
    kind: str  # "word", "number", or "symbol"
    value: str
    start: int
    end: int
    depth: int


def _scan_tokens(sql: str) -> list[_Token]:
    """Scan SQL outside string/identifier literals, rejecting comments and multiple statements."""
    tokens: list[_Token] = []
    length = len(sql)
    i = 0
    depth = 0

    while i < length:
        ch = sql[i]

        if ch.isspace():
            i += 1
            continue

        if ch == "-" and i + 1 < length and sql[i + 1] == "-":
            raise SQLValidationError("SQL comments are not allowed.")

        if ch == "/" and i + 1 < length and sql[i + 1] == "*":
            raise SQLValidationError("SQL comments are not allowed.")

        if ch == ";":
            raise SQLValidationError("Multiple SQL statements are not allowed.")

        if ch == "$":
            if _DOLLAR_QUOTE_RE.match(sql, i):
                raise SQLValidationError("Dollar-quoted strings are not allowed.")
            tokens.append(_Token("symbol", ch, i, i + 1, depth))
            i += 1
            continue

        # Handle PostgreSQL E'...' escape string literals before generic words.
        if (
            ch in ("E", "e")
            and i + 1 < length
            and sql[i + 1] == "'"
            and (i == 0 or not (sql[i - 1].isalnum() or sql[i - 1] == "_"))
        ):
            i = _skip_single_quoted(sql, i + 2, allow_backslash_escape=True)
            continue

        if ch == "'":
            i = _skip_single_quoted(sql, i + 1, allow_backslash_escape=False)
            continue

        if ch == '"':
            i = _skip_double_quoted(sql, i + 1)
            continue

        if ch == "(":
            depth += 1
            tokens.append(_Token("symbol", ch, i, i + 1, depth))
            i += 1
            continue

        if ch == ")":
            if depth == 0:
                raise SQLValidationError("Unmatched closing parenthesis.")
            tokens.append(_Token("symbol", ch, i, i + 1, depth))
            depth -= 1
            i += 1
            continue

        word_match = _WORD_RE.match(sql, i)
        if word_match:
            word = word_match.group(0)
            tokens.append(_Token("word", word.upper(), i, word_match.end(), depth))
            i = word_match.end()
            continue

        number_match = _NUMBER_RE.match(sql, i)
        if number_match:
            num = number_match.group(0)
            tokens.append(_Token("number", num, i, number_match.end(), depth))
            i = number_match.end()
            continue

        tokens.append(_Token("symbol", ch, i, i + 1, depth))
        i += 1

    if depth != 0:
        raise SQLValidationError("Unclosed parenthesis in SQL query.")

    return tokens


def _skip_single_quoted(sql: str, start: int, allow_backslash_escape: bool) -> int:
    length = len(sql)
    i = start
    while i < length:
        ch = sql[i]
        if allow_backslash_escape and ch == "\\":
            i += 2
            continue
        if ch == "'":
            if i + 1 < length and sql[i + 1] == "'":
                i += 2
                continue
            return i + 1
        i += 1
    raise SQLValidationError("Unclosed string literal in SQL query.")


def _skip_double_quoted(sql: str, start: int) -> int:
    length = len(sql)
    i = start
    while i < length:
        if sql[i] == '"':
            if i + 1 < length and sql[i + 1] == '"':
                i += 2
                continue
            return i + 1
        i += 1
    raise SQLValidationError("Unclosed quoted identifier in SQL query.")


def validate_readonly_sql(sql: str, max_rows: int = 200) -> str:
    """Validate a single read-only SQL query and enforce a safe row limit."""
    if not isinstance(sql, str):
        raise SQLValidationError("SQL query must be a string.")
    if max_rows < 1:
        raise SQLValidationError("max_rows must be at least 1.")

    cleaned = sql.strip()
    if cleaned.endswith(";"):
        cleaned = cleaned[:-1].strip()

    if not cleaned:
        raise SQLValidationError("SQL query cannot be empty.")

    tokens = _scan_tokens(cleaned)
    if not tokens:
        raise SQLValidationError("SQL query cannot be empty.")

    if tokens[0].kind != "word" or tokens[0].value not in {"SELECT", "WITH"}:
        raise SQLValidationError("Only SELECT or WITH queries are allowed.")

    for token in tokens:
        if token.kind == "word" and token.value in FORBIDDEN_KEYWORDS:
            raise SQLValidationError(f"Forbidden SQL keyword detected: {token.value}.")

    top_level_limit_idx = next(
        (
            idx
            for idx in range(len(tokens) - 1, -1, -1)
            if tokens[idx].depth == 0
            and tokens[idx].kind == "word"
            and tokens[idx].value == "LIMIT"
            and (idx == 0 or tokens[idx - 1].value != "AS")
        ),
        None,
    )

    if top_level_limit_idx is not None:
        return _cap_existing_limit(cleaned, tokens, top_level_limit_idx, max_rows)

    has_top_level_fetch = any(
        token.depth == 0 and token.kind == "word" and token.value == "FETCH"
        for token in tokens
    )
    probe_limit = max_rows + 1
    if has_top_level_fetch:
        return f"SELECT * FROM ({cleaned}) AS _ledgerlens_limit LIMIT {probe_limit}"

    return f"{cleaned} LIMIT {probe_limit}"


def _cap_existing_limit(
    sql: str,
    tokens: list[_Token],
    limit_idx: int,
    max_rows: int,
) -> str:
    value_idx = limit_idx + 1
    if value_idx >= len(tokens):
        raise SQLValidationError("LIMIT clause is missing a value.")

    value_token = tokens[value_idx]
    if value_token.kind == "word" and value_token.value in {"ALL", "NULL"}:
        return f"{sql[:value_token.start]}{max_rows}{sql[value_token.end:]}"

    if value_token.kind != "number":
        raise SQLValidationError("LIMIT clause must use a non-negative integer literal.")

    limit_value = int(value_token.value)
    if limit_value > max_rows:
        return f"{sql[:value_token.start]}{max_rows}{sql[value_token.end:]}"

    return sql
