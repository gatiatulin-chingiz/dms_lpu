"""Разбор комбинированного файла (ЗАДАНИЕ + СПИСОК ЛПУ в одном Excel)."""

from __future__ import annotations

import logging
from pathlib import Path
from typing import BinaryIO

from src.file_reader import SheetTable, read_tables
from src.header_detect import detect_header_and_map
from src.mainslab_firewall import is_mainslab_result_sheet, is_service_result_sheet
from src.contract_lpu import is_contract_lpu_sheet
from src.parse_lpu_list import LpuListDocument
from src.parse_zadanie import ZadanieDocument, ZadanieSheet

logger = logging.getLogger(__name__)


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
        logger.info(
            "Комбо-файл лист «%s»: lpu_score=%.2f conf=%.2f",
            table.name,
            score,
            det.confidence,
        )

    if not scored:
        raise ValueError("Не удалось найти лист СПИСКА ЛПУ в комбо-файле")

    scored.sort(reverse=True)
    lpu_idx = scored[0][1]
    lpu_table = tables[lpu_idx]
    lpu_det = detect_header_and_map(lpu_table.raw, section="lpu_list")
    lpu_doc = LpuListDocument(
        raw=lpu_table.raw,
        detection=lpu_det,
        mapping=dict(lpu_det.mapping),
        source_name=filename or str(path or ""),
        sheet_name=lpu_table.name,
    )

    z_sheets: list[ZadanieSheet] = []
    for i, table in enumerate(tables):
        if i == lpu_idx:
            continue
        if is_mainslab_result_sheet(table.name) or is_service_result_sheet(table.name):
            logger.info(
                "Комбо: пропуск листа «%s» (страница результата)",
                table.name,
            )
            continue
        if is_contract_lpu_sheet(table.name):
            continue
        if table.raw is None or len(table.raw) < 2:
            continue
        det = detect_header_and_map(table.raw, section="zadanie")
        z_sheets.append(
            ZadanieSheet(
                name=table.name,
                raw=table.raw,
                detection=det,
                mapping=dict(det.mapping),
            )
        )

    if not z_sheets:
        raise ValueError(
            "Не удалось отделить листы ЗАДАНИЯ от СПИСКА. "
            "Проверьте, что в файле есть и справочник ЛПУ, и таблицы задания."
        )

    z_doc = ZadanieDocument(
        sheets=z_sheets,
        source_name=filename or str(path or ""),
        contract_sheets=contract_sheets,
    )
    logger.info(
        "Комбо: СПИСОК=«%s», ЗАДАНИЕ листов=%s",
        lpu_table.name,
        len(z_sheets),
    )
    return z_doc, lpu_doc
