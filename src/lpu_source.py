"""Разрешение источника СПИСКА ЛПУ: база данных страховой → файл на сервере."""

from __future__ import annotations

import logging
import os
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import pandas as pd

from src.config_utils import ROOT, load_sources_config
from src.db_source import DatabaseSourceError, load_lpu_from_database
from src.lpu_cache import file_content_hash
from src.parse_lpu_list import load_lpu_list, materialize_lpu_list

logger = logging.getLogger(__name__)

ENV_PATH = "LPU_DEFAULT_PATH"


class LpuSource(NamedTuple):
    """df + ключ кэша + подпись источника для UI; note — почему взят не БД."""

    df: pd.DataFrame
    lpu_hash: str
    label: str
    note: str | None = None


def resolve_server_path(cfg: dict[str, Any] | None = None) -> Path | None:
    """Путь к серверному справочнику; None, если источник выключен или не задан."""
    section = (cfg if cfg is not None else load_sources_config())
    section = section.get("server_file") or {}
    if not section.get("enabled", False):
        return None
    raw = (os.getenv(ENV_PATH) or str(section.get("path") or "")).strip()
    if not raw:
        return None
    path = Path(raw)
    return path if path.is_absolute() else ROOT / path


def load_lpu_from_server_file(cfg: dict[str, Any] | None = None) -> LpuSource:
    path = resolve_server_path(cfg)
    if path is None:
        raise DatabaseSourceError(
            f"Серверный справочник не настроен: секция server_file "
            f"в config/sources.yaml или переменная {ENV_PATH}."
        )
    if not path.is_file():
        raise DatabaseSourceError(f"Справочник на сервере не найден: {path}.")

    doc = load_lpu_list(path=path, filename=path.name)
    df = materialize_lpu_list(doc)
    if len(df) == 0:
        raise DatabaseSourceError(f"В файле {path.name} не найдено строк ЛПУ.")

    updated = datetime.fromtimestamp(path.stat().st_mtime)
    label = f"Файл на сервере: {path.name} ({len(df)} строк, от {updated:%d.%m.%Y})"
    logger.info("СПИСОК ЛПУ взят из файла на сервере: %s", path)
    return LpuSource(df=df, lpu_hash=file_content_hash(path=path), label=label)


def load_db_or_server(cfg: dict[str, Any] | None = None) -> LpuSource:
    """Сначала база данных; при её недоступности — файл справочника на сервере."""
    try:
        df = load_lpu_from_database()
    except DatabaseSourceError as exc:
        note = str(exc)
    except Exception as exc:  # noqa: BLE001 — сбой коннекта не роняет сверку
        note = f"База данных недоступна: {exc}"
        logger.warning("Источник БД недоступен", exc_info=True)
    else:
        if df is None or len(df) == 0:
            note = "В базе данных нет записей ЛПУ."
        else:
            return LpuSource(df=df, lpu_hash="db", label="База данных страховой")

    try:
        source = load_lpu_from_server_file(cfg)
    except DatabaseSourceError as server_exc:
        raise DatabaseSourceError(f"{note} {server_exc}") from server_exc
    return source._replace(note=note)
