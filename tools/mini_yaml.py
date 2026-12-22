"""Zero-dependency YAML subset parser for Auctioneer rules and search configs.

Supports standard YAML constructs used in `searches/*.yaml` and `rules/*.yaml`:
- Nested block mappings and block sequences (including lists of dicts)
- Flow sequences (`[a, b]`) and flow mappings (`{k: v}`)
- Single- and double-quoted strings (with JSON/YAML escapes), booleans, ints, floats, null
- Full-line and inline `#` comments outside quotes
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any


def _strip_comment(line: str) -> str:
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == "#" and (i == 0 or line[i - 1].isspace()):
            return line[:i].rstrip()
    return line.rstrip()


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    cur: list[str] = []
    depth = 0
    in_single = False
    in_double = False
    escaped = False
    for ch in text:
        if escaped:
            cur.append(ch)
            escaped = False
            continue
        if in_double:
            cur.append(ch)
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            cur.append(ch)
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
            cur.append(ch)
        elif ch == "'":
            in_single = True
            cur.append(ch)
        elif ch in "[{":
            depth += 1
            cur.append(ch)
        elif ch in "]}":
            depth -= 1
            cur.append(ch)
        elif ch == sep and depth == 0:
            parts.append("".join(cur).strip())
            cur = []
        else:
            cur.append(ch)
    tail = "".join(cur).strip()
    if tail:
        parts.append(tail)
    return parts


def _find_key_colon(text: str) -> int:
    in_single = False
    in_double = False
    escaped = False
    for i, ch in enumerate(text):
        if escaped:
            escaped = False
            continue
        if in_double:
            if ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
            continue
        if in_single:
            if ch == "'":
                in_single = False
            continue
        if ch == '"':
            in_double = True
        elif ch == "'":
            in_single = True
        elif ch == ":" and (i + 1 == len(text) or text[i + 1].isspace()):
            return i
    return -1


def _parse_scalar(raw: str) -> Any:
    s = raw.strip()
    if s == "":
        return None
    if s.startswith("[") and s.endswith("]"):
        inner = s[1:-1].strip()
        if not inner:
            return []
        return [_parse_scalar(item) for item in _split_top_level(inner, ",")]
    if s.startswith("{") and s.endswith("}"):
        inner = s[1:-1].strip()
        if not inner:
            return {}
        out: dict[Any, Any] = {}
        for item in _split_top_level(inner, ","):
            idx = _find_key_colon(item)
            if idx < 0:
                raise ValueError(f"Invalid flow mapping entry: {item!r}")
            k = _parse_scalar(item[:idx])
            v = _parse_scalar(item[idx + 1 :])
            out[k] = v
        return out
    if len(s) >= 2 and s[0] == '"' and s[-1] == '"':
        return json.loads(s)
    if len(s) >= 2 and s[0] == "'" and s[-1] == "'":
        return s[1:-1].replace("''", "'")
    low = s.lower()
    if low in ("null", "~"):
        return None
    if low == "true":
        return True
    if low == "false":
        return False
    if re.fullmatch(r"[+-]?\d+", s):
        return int(s)
    if re.fullmatch(r"[+-]?(?:\d+\.\d*|\.\d+)(?:[eE][+-]?\d+)?", s):
        return float(s)
    return s


def _tokenize(text: str) -> list[tuple[int, str]]:
    tokens: list[tuple[int, str]] = []
    for raw_line in text.splitlines():
        cleaned = _strip_comment(raw_line)
        if not cleaned.strip():
            continue
        indent = len(cleaned) - len(cleaned.lstrip(" "))
        if "\t" in cleaned[:indent]:
            raise ValueError(f"Tabs are not allowed in YAML indentation: {raw_line!r}")
        tokens.append((indent, cleaned.strip()))
    return tokens


def _parse_block(tokens: list[tuple[int, str]], pos: int, expected_indent: int) -> tuple[Any, int]:
    if pos >= len(tokens):
        return None, pos
    indent, content = tokens[pos]
    if indent < expected_indent:
        return None, pos
    if content == "-" or content.startswith("- "):
        return _parse_seq(tokens, pos, indent)
    return _parse_map(tokens, pos, indent)


def _parse_seq(tokens: list[tuple[int, str]], pos: int, base_indent: int) -> tuple[list[Any], int]:
    items: list[Any] = []
    while pos < len(tokens):
        indent, content = tokens[pos]
        if indent < base_indent:
            break
        if indent != base_indent or not (content == "-" or content.startswith("- ")):
            break
        rest = content[1:].strip() if content.startswith("- ") else ""
        pos += 1
        if not rest:
            if pos < len(tokens) and tokens[pos][0] > base_indent:
                val, pos = _parse_block(tokens, pos, tokens[pos][0])
                items.append(val)
            else:
                items.append(None)
            continue
        colon_idx = _find_key_colon(rest)
        if colon_idx >= 0 and not (rest.startswith("{") or rest.startswith("[")):
            # Inline start of a dict inside a sequence item
            item_indent = base_indent + 2
            k = _parse_scalar(rest[:colon_idx])
            v_raw = rest[colon_idx + 1 :].strip()
            entry: dict[Any, Any] = {}
            if v_raw:
                entry[k] = _parse_scalar(v_raw)
            elif pos < len(tokens) and tokens[pos][0] > item_indent:
                entry[k], pos = _parse_block(tokens, pos, tokens[pos][0])
            else:
                entry[k] = None
            if pos < len(tokens) and tokens[pos][0] >= item_indent:
                more, pos = _parse_map(tokens, pos, tokens[pos][0])
                entry.update(more)
            items.append(entry)
        else:
            items.append(_parse_scalar(rest))
    return items, pos


def _parse_map(tokens: list[tuple[int, str]], pos: int, base_indent: int) -> tuple[dict[Any, Any], int]:
    mapping: dict[Any, Any] = {}
    while pos < len(tokens):
        indent, content = tokens[pos]
        if indent < base_indent:
            break
        if indent != base_indent:
            raise ValueError(f"Unexpected indentation at line token: {content!r}")
        if content == "-" or content.startswith("- "):
            break
        colon_idx = _find_key_colon(content)
        if colon_idx < 0:
            raise ValueError(f"Expected mapping key: value, got {content!r}")
        key = _parse_scalar(content[:colon_idx])
        val_raw = content[colon_idx + 1 :].strip()
        pos += 1
        if val_raw:
            mapping[key] = _parse_scalar(val_raw)
        elif pos < len(tokens) and tokens[pos][0] > base_indent:
            val, pos = _parse_block(tokens, pos, tokens[pos][0])
            mapping[key] = val
        elif pos < len(tokens) and tokens[pos][0] == base_indent and (
            tokens[pos][1] == "-" or tokens[pos][1].startswith("- ")
        ):
            val, pos = _parse_seq(tokens, pos, base_indent)
            mapping[key] = val
        else:
            mapping[key] = None
    return mapping, pos


def load_yaml_text(text: str) -> Any:
    tokens = _tokenize(text)
    if not tokens:
        return {}
    data, _ = _parse_block(tokens, 0, tokens[0][0])
    return data


def load_yaml_file(path: Path | str) -> Any:
    return load_yaml_text(Path(path).read_text(encoding="utf-8"))
