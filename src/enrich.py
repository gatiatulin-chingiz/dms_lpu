"""Обогащение строк ЗАДАНИЯ данными из СПИСКА ЛПУ."""

from __future__ import annotations

import logging
import re
from typing import Any, Iterable

import pandas as pd

from src.config_utils import load_column_mapping
from src.match import (
    STATUS_FOUND,
    STATUS_MULTI,
    STATUS_NO_DATA,
    STATUS_NOT_FOUND,
    STATUS_REVIEW,
    MatchResult,
)
from src.normalize import normalize_header_cell

logger = logging.getLogger(__name__)


def _display_matched(match: MatchResult, key: str, fallback: str) -> str:
    """Несколько кодов — все значения поля построчно, иначе обычное значение."""
    if "\n" not in str(match.enrich.get("code") or ""):
        return fallback
    return str(match.enrich.get(key) or fallback)


def enrich_sheet(
    zadanie_df: pd.DataFrame,
    matches: Iterable[MatchResult],
) -> pd.DataFrame:
    """
    Сохраняет исходные колонки ЗАДАНИЯ, заполняет ответные колонки ТЗ,
    добавляет enrich + служебные.
    """
    mapping_cfg = load_column_mapping()
    enrich_cols: dict[str, str] = mapping_cfg.get("enrich_columns", {})
    result_cols: dict[str, str] = mapping_cfg.get("result_columns", {})
    fill_existing: dict[str, Any] = mapping_cfg.get("fill_existing_columns", {})

    matches_list = list(matches)
    if len(matches_list) != len(zadanie_df):
        raise ValueError(
            f"Число совпадений ({len(matches_list)}) != числу строк ({len(zadanie_df)})"
        )

    base_cols = [c for c in zadanie_df.columns if not str(c).startswith("_")]
    out = zadanie_df[base_cols].copy()

    # --- заполнение уже существующих колонок ЗАДАНИЯ ---
    for _logical, spec in fill_existing.items():
        aliases, value_from = _parse_fill_spec(spec)
        target = _find_column(out, aliases)
        if target is None:
            continue
        values = []
        for i, m in enumerate(matches_list):
            current = out.iloc[i][target]
            if not _is_empty(current):
                values.append(current)
                continue
            values.append(_resolve_fill_value(m, value_from))
        out[target] = values

    # --- новые enrich-колонки ---
    existing_lower = {normalize_header_cell(c) for c in out.columns}
    for key, title in enrich_cols.items():
        title_key = normalize_header_cell(title)
        # наши «Код ЛПУ» / «ФОЗЛ» / «ВМП» всегда отдельными колонками
        if key in {"code", "fozl", "vmp"}:
            out[title] = [m.enrich.get(key, "") for m in matches_list]
            existing_lower.add(title_key)
            continue
        if title_key in existing_lower:
            col = next(
                c for c in out.columns if normalize_header_cell(c) == title_key
            )
            updated = []
            for i, m in enumerate(matches_list):
                current = out.iloc[i][col]
                new_val = m.enrich.get(key, "")
                updated.append(new_val if _is_empty(current) and new_val else current)
            out[col] = updated
        else:
            out[title] = [m.enrich.get(key, "") for m in matches_list]

    # --- служебные ---
    status_title = result_cols.get("match_status", "Статус сверки")
    conf_title = result_cols.get("confidence", "Уверенность, %")
    name_title = result_cols.get("matched_name", "Найденное ЛПУ")
    addr_title = result_cols.get("matched_address", "Найденный адрес")
    alt_title = result_cols.get("alternatives", "Альтернативы")
    comment_title = result_cols.get("comment", "Комментарий")

    out[status_title] = [m.status for m in matches_list]
    out[conf_title] = [m.confidence for m in matches_list]
    out[name_title] = [
        _display_matched(m, "name_short", m.matched_name) for m in matches_list
    ]
    out[addr_title] = [
        _display_matched(m, "address_list", m.matched_address)
        for m in matches_list
    ]
    out[alt_title] = [m.alternatives for m in matches_list]
    out[comment_title] = [m.comment for m in matches_list]

    out = convert_franchise_percent(out)

    logger.info("Обогащён лист: %s строк, %s колонок", len(out), out.shape[1])
    return out


def _parse_fill_spec(spec: Any) -> tuple[list[str], str]:
    if isinstance(spec, dict):
        aliases = list(spec.get("aliases") or [])
        value_from = str(spec.get("value_from") or "")
        return aliases, value_from
    if isinstance(spec, list):
        return [str(a) for a in spec], ""
    return [], ""


def _find_column(df: pd.DataFrame, aliases: list[str]) -> str | None:
    norm_aliases = {normalize_header_cell(a) for a in aliases}
    # также без перевода строк
    for col in df.columns:
        key = normalize_header_cell(col)
        key_flat = re.sub(r"\s+", " ", key)
        if key in norm_aliases or key_flat in norm_aliases:
            return col
        for alias in norm_aliases:
            alias_flat = re.sub(r"\s+", " ", alias)
            if alias_flat and (alias_flat in key_flat or key_flat in alias_flat):
                # для длинных заголовков вроде «Работаете ли с Данным ЛПУ...»
                if "работаете" in alias_flat and "работаете" in key_flat:
                    return col
                if "вид доступа" in alias_flat and "вид доступа" in key_flat and "требуемый" not in key_flat:
                    return col
                if alias_flat == key_flat:
                    return col
    return None


def _is_empty(val: object) -> bool:
    if val is None:
        return True
    if isinstance(val, float) and pd.isna(val):
        return True
    return str(val).strip() in {"", "nan", "None"}


def _resolve_fill_value(match: MatchResult, value_from: str) -> str:
    if value_from == "works_with":
        return _works_with_value(match)
    if value_from == "access_type":
        return fozl_to_access_type(match.enrich.get("fozl", ""))
    if value_from:
        return str(match.enrich.get(value_from, "") or "")
    return ""


def _works_with_value(match: MatchResult) -> str:
    if match.status in {STATUS_NOT_FOUND, STATUS_NO_DATA}:
        return "НЕТ"
    if match.status in {STATUS_FOUND, STATUS_MULTI, STATUS_REVIEW}:
        status_lpu = (match.enrich.get("status") or "").upper()
        if "ЛИКВИД" in status_lpu or "НЕ РАБОТ" in status_lpu:
            return "НЕТ"
        if match.enrich.get("code") or match.matched_name:
            return "ДА"
    return ""


def fozl_to_access_type(fozl: str) -> str:
    """ФОЗЛ → вид доступа: ПД — прямой, ГП — гарантийное письмо."""
    text = (fozl or "").upper().replace(" ", "")
    if not text or text in {"НЕТ", "NAN", "-"}:
        return ""
    has_pd = "ПД" in text
    has_gp = "ГП" in text
    if has_pd and has_gp:
        return "прямой / через пульт"
    if has_pd:
        return "прямой"
    if has_gp:
        return "через пульт"
    return ""


def convert_franchise_percent(df: pd.DataFrame) -> pd.DataFrame:
    """В колонках «% Франшизы» значения 0..1 превращает в проценты (0.1 → 10)."""
    mapping_cfg = load_column_mapping()
    aliases = [
        normalize_header_cell(a)
        for a in mapping_cfg.get("franchise_column_aliases", [])
    ]
    out = df.copy()
    for col in out.columns:
        norm = normalize_header_cell(col)
        if norm not in aliases and "франшиз" not in norm:
            continue
        out[col] = [_to_percent(v) for v in out[col]]
    return out


def _to_percent(val: object) -> object:
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return val
    try:
        num = float(str(val).replace("%", "").replace(",", ".").strip())
    except (TypeError, ValueError):
        return val
    if 0 < abs(num) <= 1:
        return round(num * 100, 4)
    return num


def summarize_matches(matches: Iterable[MatchResult]) -> dict[str, int]:
    counts = {
        "total": 0,
        "found": 0,
        "partial_or_review": 0,
        "multi": 0,
        "not_found": 0,
        "no_data": 0,
    }
    for m in matches:
        counts["total"] += 1
        if m.status == STATUS_FOUND:
            counts["found"] += 1
        elif m.status == STATUS_MULTI:
            counts["multi"] += 1
            counts["partial_or_review"] += 1
        elif m.status == STATUS_REVIEW:
            counts["partial_or_review"] += 1
        elif m.status == STATUS_NOT_FOUND:
            counts["not_found"] += 1
        elif m.status == STATUS_NO_DATA:
            counts["no_data"] += 1
    return counts
