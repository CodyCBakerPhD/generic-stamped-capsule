"""
Write a specification as TOML, for a consumer that forms one per run.

Python reads TOML (``tomllib``) but does not write it. Only what a specification holds is written:
tables, arrays of tables, strings, integers, floats, booleans, and arrays of those or of inline
tables. A ``None`` leaves its key out, since TOML has no null.
"""

import json
import math
import re

__all__ = [
    "TomlError",
    "format_toml",
]

_BARE_KEY_RE = re.compile(r"[A-Za-z0-9_-]+")


class TomlError(TypeError):
    """Signal a value that TOML cannot hold."""


def _key(key: object, /) -> str:
    if not isinstance(key, str):
        message = f"A TOML key must be a string, not {key!r}."
        raise TomlError(message)
    # A JSON string is a TOML basic string: its escapes are TOML's too.
    return key if _BARE_KEY_RE.fullmatch(key) else json.dumps(key, ensure_ascii=False)


def _value(value: object, /) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        if not math.isfinite(value):
            message = f"TOML holds no {value!r} in a specification."
            raise TomlError(message)
        return repr(value)
    if isinstance(value, str):
        return json.dumps(value, ensure_ascii=False)
    if isinstance(value, list | tuple):
        return "[" + ", ".join(_value(item) for item in value if item is not None) + "]"
    if isinstance(value, dict):
        entries = [f"{_key(key)} = {_value(item)}" for key, item in value.items() if item is not None]
        return "{ " + ", ".join(entries) + " }" if entries else "{}"
    message = f"TOML cannot hold {value!r}, of type {type(value).__name__}."
    raise TomlError(message)


def _is_table_array(value: object, /) -> bool:
    return isinstance(value, list | tuple) and bool(value) and all(isinstance(item, dict) for item in value)


def _table(*, path: list[str], table: dict, lines: list[str]) -> None:
    plain = {key: value for key, value in table.items() if value is not None}
    for key, value in plain.items():
        if not isinstance(value, dict) and not _is_table_array(value):
            lines.append(f"{_key(key)} = {_value(value)}")
    for key, value in plain.items():
        name = [*path, _key(key)]
        if isinstance(value, dict):
            lines.extend(["", f"[{'.'.join(name)}]"])
            _table(path=name, table=value, lines=lines)
        elif _is_table_array(value):
            for item in value:
                lines.extend(["", f"[[{'.'.join(name)}]]"])
                _table(path=name, table=item, lines=lines)


def format_toml(document: dict, /) -> str:
    """
    Write a document as TOML, which ``tomllib`` reads back as the same document.

    Parameters
    ----------
    document : dict
        The document. Keys whose value is ``None`` are left out.

    Returns
    -------
    str
        The TOML.

    Raises
    ------
    TomlError
        If the document holds a value that TOML cannot.

    """
    lines: list[str] = []
    _table(path=[], table=document, lines=lines)
    return "\n".join(lines).strip("\n") + "\n"
