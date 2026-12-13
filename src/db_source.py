"""Заглушка источника СПИСКА ЛПУ из БД."""

from __future__ import annotations

import logging

import pandas as pd

from src.config_utils import load_sources_config

logger = logging.getLogger(__name__)


class DatabaseSourceError(Exception):
    pass


def load_lpu_from_database() -> pd.DataFrame:
    """
    Заглушка. Реальное подключение не реализовано.
    """
    cfg = load_sources_config()
    db = cfg.get("database", {})
    if not db.get("enabled"):
        raise DatabaseSourceError(
            "Источник БД отключён в config/sources.yaml. "
            "Загрузите файл СПИСОК ЛПУ."
        )
    logger.warning("Вызвана заглушка БД")
    raise DatabaseSourceError(
        db.get(
            "description",
            "Подключение к БД ещё не реализовано. Загрузите файл СПИСОК ЛПУ.",
        )
    )
