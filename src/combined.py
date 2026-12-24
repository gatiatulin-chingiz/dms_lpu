"""Разбор комбинированного файла (ЗАДАНИЕ + СПИСОК ЛПУ в одном Excel)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import BinaryIO

from src.contract_lpu import is_contract_lpu_sheet
from src.file_reader import SheetTable, read_tables
from src.header_detect import detect_header_and_map
from src.mainslab_firewall import is_mainslab_result_sheet, is_service_result_sheet
from src.parse_lpu_list import LpuListDocument
from src.parse_zadanie import ZadanieDocument, ZadanieSheet, zadanie_from_tables

logger = logging.getLogger(__name__)


def combined_has_lpu_list(tables: list[SheetTable]) -> bool:
    """В таблицах есть явный лист-справочник ЛПУ (название + код + адрес)."""
    for table in tables:
        raw = getattr(table, "raw", None)
        if raw is None or len(raw) < 2:
            continue
        if is_mainslab_result_sheet(table.name) or is_service_result_sheet(table.name):
            continue
        if is_contract_lpu_sheet(table.name):
            continue
        name_l = (table.name or "").lower().replace("ё", "е")
        looks_named = (
            "список" in name_l
            or "справочник" in name_l
            or "реестр" in name_l
            or ("база" in name_l and "лпу" in name_l)
            or ("лпу" in name_l and "тз" not in name_l)
        )
        if not looks_named:
            continue
        det = detect_header_and_map(raw, section="lpu_list")
        mapping = det.mapping
        if (
            mapping.get("code")
            and (mapping.get("name_short") or mapping.get("name_full"))
            and mapping.get("address")
        ):
            return True
    return False


def split_combined_tables(
    tables: list[SheetTable],
    *,
    source_name: str = "",
    lpu_idx: int | None = None,
) -> tuple[ZadanieDocument, LpuListDocument]:
    """Делит уже прочитанные листы на ЗАДАНИЕ и СПИСОК ЛПУ."""
    if not tables:
        raise ValueError("В файле нет листов")

    contract_sheets: list[SheetTable] = []
    scored: list[tuple[float, int]] = []
    for i, table in enumerate(tables):
        if is_mainslab_result_sheet(table.name) or is_service_result_sheet(table.name):
            continue
        if is_contract_lpu_sheet(table.name):
            logger.info("Комбо: лист «%s» — ЛПУ из договора", table.name)
            contract_sheets.append(table)
            continue
        if i == lpu_idx:
            continue
        det = detect_header_and_map(table.raw, section="lpu_list")
        bonus = 0.0
        name_l = (table.name or "").lower()
        if "список" in name_l or ("лпу" in name_l and "тз" not in name_l):
            bonus += 1.0
        # много строк — скорее справочник
        if len(table.raw) > 1000:
            bonus += 0.5
        has_fields = bool(
            det.mapping.get("code")
            and (det.mapping.get("name_short") or det.mapping.get("name_full"))
            and det.mapping.get("address")
        )
        score = det.confidence + bonus + (1.0 if has_fields else 0.0)
        scored.append((score, i))

    if lpu_idx is None:
        if not scored:
            raise ValueError("Не удалось найти лист СПИСКА ЛПУ в комбо-файле")
        scored.sort(reverse=True)
        lpu_idx = scored[0][1]
    if not (0 <= lpu_idx < len(tables)):
        raise ValueError("Не удалось найти лист СПИСКА ЛПУ в комбо-файле")

    lpu_table = tables[lpu_idx]
    lpu_det = detect_header_and_map(lpu_table.raw, section="lpu_list")
    lpu_doc = LpuListDocument(
        raw=lpu_table.raw,
        detection=lpu_det,
        mapping=dict(lpu_det.mapping),
        source_name=source_name,
        sheet_name=lpu_table.name,
    )

    remaining = [t for i, t in enumerate(tables) if i != lpu_idx]
    z_doc = zadanie_from_tables(remaining, source_name=source_name)
    z_doc.contract_sheets = contract_sheets
    if not z_doc.sheets:
        raise ValueError(
            "Не удалось отделить листы ЗАДАНИЯ от СПИСКА. "
            "Проверьте, что в файле есть и справочник ЛПУ, и таблицы задания."
        )
    # ZadanieSheet живёт без raw исходного листа? raw сохраняется в materialize.
    logger.info(
        "Комбо: СПИСОК=«%s», ЗАДАНИЕ листов=%s",
        lpu_table.name,
        len(z_doc.sheets),
    )
    return z_doc, lpu_doc


def split_combined_file(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
) -> tuple[ZadanieDocument, LpuListDocument]:
    """
    Определяет лист СПИСКА ЛПУ и остальные как ЗАДАНИЕ.
    Критерий: максимальный score шапки section=lpu_list и наличие кода/наименования.

    Листы «ЛПУ из договора» / «ЛПУ текущий договор» не участвуют в выборе
    СПИСКА и не попадают в ЗАДАНИЕ — они возвращаются в
    `z_doc.contract_sheets` (второй барьер).
    """
    tables = read_tables(path=path, file_obj=file_obj, filename=filename)
    return split_combined_tables(
        tables, source_name=filename or str(path or "")
    )
