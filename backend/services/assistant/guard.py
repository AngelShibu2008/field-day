"""Deterministic checks on LLM output. They don't trust the model; they verify it."""

import json
import re
from typing import Any

from pydantic import BaseModel


def _norm(text: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"[^\w%°\s]", " ", text.lower())).strip()


def quoted(quote: str | None, source: str) -> bool:
    """True if `quote` appears in `source` (case, punctuation and spacing ignored)."""
    q = _norm(quote or "")
    return bool(q) and q in _norm(source)


def check_quotes(parsed: BaseModel, source: str, pairs: dict[str, str], lists: tuple[str, ...] = ()) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Keep only values whose supporting quote is really in the user's text."""
    data = parsed.model_dump()
    kept: dict[str, Any] = {}
    dropped: list[dict[str, str]] = []
    for value_field, quote_field in pairs.items():
        value = data.get(value_field)
        if value is None:
            continue
        if quoted(data.get(quote_field), source):
            kept[value_field] = value
        else:
            dropped.append({"field": value_field, "reason": "not supported by the user's words"})
    for list_field in lists:
        items = [q for q in data.get(list_field) or [] if quoted(q, source)]
        if len(items) != len(data.get(list_field) or []):
            dropped.append({"field": list_field, "reason": "some items weren't quotes from the user's words"})
        if items:
            kept[list_field] = items
    return kept, dropped


_NUMBER = re.compile(r"(?<![\w.])-?\d+(?:\.\d+)?")
_TIME = re.compile(r"T(\d{2}):(\d{2})")


def allowed_numbers(facts: Any) -> set[float]:
    """Every number in the facts, plus forms a writer would naturally use for them."""
    text = json.dumps(facts, default=str)
    nums: set[float] = set()
    for m in _NUMBER.finditer(text):
        v = float(m.group())
        nums.update({v, round(v), round(v, 1), round(v, 2), abs(v)})
        if 0 <= v <= 1:  # scores and probabilities may be written as percentages
            nums.update({round(v * 100), round(v * 100, 1)})
    for h, mi in _TIME.findall(text):  # 13:00 may be written as "1 PM"
        nums.update({float(int(h)), float(int(h) % 12 or 12), float(int(mi))})
    nums.update({float(n) for n in range(0, 8)})  # counts like "two of three", ordinals
    return nums


def unsupported_numbers(text: str, facts: Any) -> list[str]:
    allowed = allowed_numbers(facts)
    bad = []
    for m in _NUMBER.finditer(text):
        v = float(m.group())
        if v not in allowed and round(v) not in allowed:
            bad.append(m.group())
    return bad
