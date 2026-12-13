"""Стена от Mainslab: эталон только для метрик, не для входа сверки.

Правило: колонки и листы, которые Mainslab добавляет или заполняет,
нельзя использовать как вход матчинга (имя/адрес/поиск).
"""

from __future__ import annotations

import re

# Листы-ответы Mainslab (не задание)
_RESULT_SHEET_RE = re.compile(
    r"(^result)|(^result_)|(result_mains)|(результирующ)",
    re.IGNORECASE,
)

# Наша страница результата: похожа на лист Mainslab, но эталоном не является
SERVICE_RESULT_SHEET = "result service lab"

# Заголовки колонок ответа Mainslab / служебные после сверки
_MAINSLAB_COL_MARKERS = (
    "id исх",
    "исх",
    "код лпу_2",
    "статус сверки",
    "статус записи",
    "уверенность",
    "найденн",
    "альтернатив",
    "совпаден",
    "комментарий сверки",
    "predicted",
    "mainslab",
)

# semantic_anchors живут только в config/column_mapping.yaml (header_detect)


def is_service_result_sheet(name: str) -> bool:
    """Наша страница Result_Service_Lab (не эталон Mainslab)."""
    low = (name or "").strip().lower().replace("ё", "е")
    return re.sub(r"[\s_]+", " ", low).strip() == SERVICE_RESULT_SHEET


def is_mainslab_result_sheet(name: str) -> bool:
    """True, если лист — ответ/отчёт Mainslab, а не задание."""
    if is_service_result_sheet(name):
        return False
    low = (name or "").strip().lower().replace("ё", "е")
    if not low:
        return False
    if _RESULT_SHEET_RE.search(low):
        return True
    if "результирующ" in low:
        return True
    return False


def is_tz_input_sheet(name: str) -> bool:
    """Лист можно брать как задание."""
    return not is_mainslab_result_sheet(name)


def is_mainslab_answer_column(col_name: str) -> bool:
    """True, если заголовок похож на колонку ответа Mainslab (не вход ТЗ)."""
    low = (col_name or "").strip().lower().replace("ё", "е")
    if not low or low.startswith("_"):
        return False
    # дубликаты «код лпу_2», «код_2» после склейки шапок
    if re.search(r"код\s*лпу[_\s]*\d+", low) or re.search(r"^код_\d+$", low):
        return True
    for m in _MAINSLAB_COL_MARKERS:
        if m in low:
            return True
    return False


def filter_input_columns(columns: list[str]) -> list[str]:
    """Колонки, допустимые для маппинга входа сверки."""
    return [c for c in columns if not is_mainslab_answer_column(c)]
