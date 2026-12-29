"""The reference that stands in a config where a key used to be: {{keychain:NAME}}

Double braces, because several apps already give ``${...}`` a meaning of their own.
"""

from __future__ import annotations

import re
from typing import Callable, Dict, List

NAME = r"[A-Za-z0-9][A-Za-z0-9._/-]*"
REF = re.compile(r"\{\{keychain:(" + NAME + r")\}\}")


def ref(name: str) -> str:
    return "{{keychain:" + name + "}}"


def names_in(text: str) -> List[str]:
    return REF.findall(text)


def fill(text: str, lookup: Callable[[str], str]) -> str:
    return REF.sub(lambda m: lookup(m.group(1)), text)


def fill_all(value, lookup: Callable[[str], str]):
    """fill() through nested lists and dicts."""
    if isinstance(value, str):
        return fill(value, lookup)
    if isinstance(value, list):
        return [fill_all(v, lookup) for v in value]
    if isinstance(value, dict):
        return {k: fill_all(v, lookup) for k, v in value.items()}
    return value


def names_in_all(value) -> List[str]:
    if isinstance(value, str):
        return names_in(value)
    if isinstance(value, dict):
        value = list(value.values())
    if isinstance(value, list):
        out: Dict[str, None] = {}
        for v in value:
            for n in names_in_all(v):
                out[n] = None
        return list(out)
    return []


def clean_name(text: str) -> str:
    text = re.sub(r"[^A-Za-z0-9._-]+", "-", text).strip("-._")
    return text or "key"
