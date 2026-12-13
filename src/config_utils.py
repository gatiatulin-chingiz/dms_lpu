"""Общие утилиты: загрузка конфигов, пути проекта."""

from __future__ import annotations

from functools import lru_cache
from pathlib import Path
from typing import Any

import yaml

ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = ROOT / "config"
CACHE_DIR = ROOT / "cache" / "lpu_list"


def load_yaml(path: Path | str) -> dict[str, Any]:
    with open(path, encoding="utf-8") as f:
        data = yaml.safe_load(f) or {}
    if not isinstance(data, dict):
        raise ValueError(f"Ожидался dict в {path}")
    return data


@lru_cache(maxsize=4)
def _load_yaml_cached(path_str: str, mtime_ns: int) -> dict[str, Any]:
    return load_yaml(path_str)


def _cached_config(path: Path) -> dict[str, Any]:
    """Кэш по path+mtime; возвращаем shallow-copy (callers могут мутировать)."""
    resolved = path.resolve()
    try:
        mtime_ns = resolved.stat().st_mtime_ns
    except OSError:
        mtime_ns = 0
    data = _load_yaml_cached(str(resolved), mtime_ns)
    return dict(data)


def load_column_mapping() -> dict[str, Any]:
    return _cached_config(CONFIG_DIR / "column_mapping.yaml")


def load_matching_config() -> dict[str, Any]:
    return _cached_config(CONFIG_DIR / "matching.yaml")


def load_sources_config() -> dict[str, Any]:
    return _cached_config(CONFIG_DIR / "sources.yaml")
