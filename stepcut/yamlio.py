"""Fast YAML reading: libyaml's C parser when PyYAML has it, and a cache for files that have not changed.

The web UI polls the project list every few seconds and every poll reads a few hundred brief, scenario and
edit files; with the pure-Python parser that alone took about 3 seconds.
"""
from __future__ import annotations

import copy
from pathlib import Path

import yaml

_LOADER = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
_cache: dict[str, tuple[tuple[int, int], object]] = {}


def loads(text: str):
    """yaml.safe_load, with the C parser when there is one."""
    return yaml.load(text, Loader=_LOADER)


def load_file(p: Path) -> dict:
    """A YAML file as a dict ({} if missing or empty), parsed again only when its size or time changes.
    Answers a copy, so callers may change it freely."""
    try:
        st = p.stat()
    except (FileNotFoundError, NotADirectoryError):
        return {}
    key, name = (st.st_mtime_ns, st.st_size), str(p)
    hit = _cache.get(name)
    if hit is None or hit[0] != key:
        hit = (key, loads(p.read_text(encoding="utf-8")) or {})
        _cache[name] = hit
    return copy.deepcopy(hit[1])
