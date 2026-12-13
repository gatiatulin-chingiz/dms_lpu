"""Чтение и подготовка файла ЗАДАНИЕ."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from pathlib import Path
from typing import BinaryIO

import pandas as pd

from src.file_reader import SheetTable, read_tables
from src.header_detect import ColumnMappingResult, apply_header, detect_header_and_map
from src.mainslab_firewall import (
    is_mainslab_answer_column,
    is_mainslab_result_sheet,
    is_service_result_sheet,
)
from src.contract_lpu import is_contract_lpu_sheet
from src.normalize import (
    coalesce_name_address,
    split_name_and_address,
    _looks_like_address,
)

logger = logging.getLogger(__name__)


def sheet_eligible_for_matching(
    df: pd.DataFrame,
    mapping: dict | None,
) -> bool:
    """Лист годится для сверки: есть источник имени+адреса и достаточно адресных строк.

    Общий гейт для pipeline и parity (1:1).
    """
    mapping = mapping or {}
    has_name = bool(mapping.get("name") or mapping.get("name_and_address"))
    has_addr = bool(mapping.get("address") or mapping.get("name_and_address"))
    if not has_name or not has_addr:
        return False
    cols = set(df.columns)
    if "_lpu_name" not in cols or "_lpu_address" not in cols:
        return False

    def _ok(v: object) -> str:
        s = str(v or "").strip()
        if not s or s.lower() in {"nan", "none"}:
            return ""
        return s

    names = [_ok(v) for v in df["_lpu_name"].tolist()]
    addrs = [_ok(v) for v in df["_lpu_address"].tolist()]
    named = [(n, a) for n, a in zip(names, addrs) if n]
    if not named:
        return False
    n_good_addr = sum(
        1
        for _, a in named
        if a and len(a) >= 8 and _looks_like_address(a)
    )
    # абсолютный порог: программные листы дают 0, перечни ЛПУ — десятки+
    # доля не подходит (в перечне много шапок разделов без адреса)
    return n_good_addr >= 8


@dataclass
class ZadanieSheet:
    name: str
    raw: pd.DataFrame
    detection: ColumnMappingResult
    data: pd.DataFrame | None = None
    mapping: dict[str, str | None] = field(default_factory=dict)
    source_format: str = ""
    warnings: list[str] = field(default_factory=list)


@dataclass
class ZadanieDocument:
    sheets: list[ZadanieSheet]
    source_name: str = ""
    # листы «ЛПУ из договора» / «ЛПУ текущий договор» — второй барьер, не задание
    contract_sheets: list[SheetTable] = field(default_factory=list)


def load_zadanie(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
    *,
    include_result_sheets: bool = False,
) -> ZadanieDocument:
    """
    Читает ЗАДАНИЕ.

    По умолчанию листы-ответы Mainslab (result_*, «Результирующий список»)
    пропускаются — они только эталон для метрик, не вход сверки.
    include_result_sheets=True — загрузить и их (служебные сценарии).

    Листы «ЛПУ из договора» / «ЛПУ текущий договор» в сверку со СПИСКОМ не
    идут: они попадают в contract_sheets и используются как второй барьер.
    """
    tables = read_tables(path=path, file_obj=file_obj, filename=filename)
    sheets: list[ZadanieSheet] = []
    contract_sheets: list[SheetTable] = []
    for table in tables:
        if is_service_result_sheet(table.name):
            logger.info(
                "Пропуск листа «%s»: наша страница результата, не задание",
                table.name,
            )
            continue
        if not include_result_sheets and is_mainslab_result_sheet(table.name):
            logger.info(
                "Пропуск листа «%s»: ответ Mainslab, не задание",
                table.name,
            )
            continue
        if is_contract_lpu_sheet(table.name):
            logger.info(
                "Лист «%s»: список ЛПУ из договора — в сверку не идёт (второй барьер)",
                table.name,
            )
            contract_sheets.append(table)
            continue
        # пустые / почти пустые листы
        if table.raw is None or len(table.raw) < 2 or table.raw.shape[1] < 1:
            logger.info("Пропуск пустого листа «%s»", table.name)
            continue
        det = detect_header_and_map(table.raw, section="zadanie")
        sheets.append(
            ZadanieSheet(
                name=table.name,
                raw=table.raw,
                detection=det,
                mapping=dict(det.mapping),
                source_format=table.source_format,
                warnings=list(table.warnings or []),
            )
        )
        logger.info(
            "ЗАДАНИЕ лист «%s»: кандидат шапки=%s, conf=%.2f",
            table.name,
            det.header_row,
            det.confidence,
        )
    if not sheets and tables:
        # файл только из result_* (как Mainslab после PDF) — предупредим
        only_result = all(
            is_mainslab_result_sheet(t.name) or is_service_result_sheet(t.name)
            for t in tables
        )
        if only_result:
            logger.warning(
                "В файле только листы-ответы Mainslab — нет листов задания для сверки"
            )
    return ZadanieDocument(
        sheets=sheets,
        source_name=filename or str(path or ""),
        contract_sheets=contract_sheets,
    )


def load_mainslab_gold_sheets(
    path: str | Path | None = None,
    file_obj: BinaryIO | None = None,
    filename: str | None = None,
) -> ZadanieDocument:
    """Только листы-эталоны Mainslab (для паритета)."""
    tables = read_tables(path=path, file_obj=file_obj, filename=filename)
    sheets: list[ZadanieSheet] = []
    for table in tables:
        if not is_mainslab_result_sheet(table.name):
            continue
        if table.raw is None or len(table.raw) < 2:
            continue
        det = detect_header_and_map(table.raw, section="zadanie")
        sheets.append(
            ZadanieSheet(
                name=table.name,
                raw=table.raw,
                detection=det,
                mapping=dict(det.mapping),
                source_format=table.source_format,
                warnings=list(table.warnings or []),
            )
        )
    return ZadanieDocument(sheets=sheets, source_name=filename or str(path or ""))


def materialize_sheet(
    sheet: ZadanieSheet,
    header_row: int | None = None,
    mapping: dict[str, str | None] | None = None,
) -> pd.DataFrame:
    """Применяет шапку и маппинг, добавляет служебные поля name/address."""
    row = header_row if header_row is not None else sheet.detection.header_row
    det = detect_header_and_map(
        sheet.raw, section="zadanie", forced_header_row=row
    )
    cols = det.columns
    df = apply_header(sheet.raw, row, columns=cols)
    use_map = mapping if mapping is not None else det.mapping
    sheet.mapping = dict(use_map)
    sheet.detection = det

    name_col = use_map.get("name")
    addr_col = use_map.get("address")
    combined_col = use_map.get("name_and_address")
    city_col = use_map.get("city")
    inn_col = use_map.get("inn")
    ogrn_col = use_map.get("ogrn")
    code_col = use_map.get("code")
    vmp_col = use_map.get("vmp")
    # стена Mainslab: ответные колонки не кладём во входные служебные поля
    if code_col and is_mainslab_answer_column(code_col):
        code_col = None
    if vmp_col and is_mainslab_answer_column(vmp_col):
        # ВМП из блока ответа Mainslab не используем; входной ВМП ТЗ обычно без маркеров
        pass
    if name_col and is_mainslab_answer_column(name_col):
        name_col = None
    if addr_col and is_mainslab_answer_column(addr_col):
        addr_col = None
    if combined_col and is_mainslab_answer_column(combined_col):
        combined_col = None

    names: list[str] = []
    addrs: list[str] = []
    for _, r in df.iterrows():
        name = _cell(r, name_col)
        addr = _cell(r, addr_col)
        if combined_col:
            combined = _cell(r, combined_col)
            if combined:
                n2, a2 = split_name_and_address(combined)
                # combined часто единственный источник (лист 2.11)
                if not name:
                    name = n2 or combined
                # адрес из combo приоритетнее (не затирать ВМП/услугой)
                if a2:
                    addr = a2
                elif not addr or not _looks_like_address(addr):
                    addr = a2 or ""
                # если «имя» целиком адрес — разложим
                if name and not addr and a2:
                    name, addr = n2, a2
                elif name and not addr:
                    n3, a3 = split_name_and_address(name)
                    if a3:
                        name, addr = n3 or name, a3
        # улица в «названии», в адресе только метро (дети / доплата)
        name, addr = coalesce_name_address(name, addr)
        names.append(name)
        addrs.append(addr)

    df = df.copy()
    df["_lpu_name"] = names
    df["_lpu_address"] = addrs
    df["_lpu_city"] = [_cell(r, city_col) for _, r in df.iterrows()]
    df["_lpu_inn"] = [_cell(r, inn_col) for _, r in df.iterrows()]
    df["_lpu_ogrn"] = [_cell(r, ogrn_col) for _, r in df.iterrows()]
    df["_lpu_code"] = [_cell(r, code_col) for _, r in df.iterrows()]
    df["_lpu_vmp"] = [_cell(r, vmp_col) for _, r in df.iterrows()]
    df["_sheet_name"] = sheet.name

    # убрать полностью пустые строки (все исходные колонки пустые)
    original_cols = [c for c in df.columns if not c.startswith("_")]
    if original_cols:
        mask = df[original_cols].apply(
            lambda row: any(str(v).strip() not in {"", "None", "nan"} for v in row if v is not None),
            axis=1,
        )
        # не удаляем строки по ТЗ — оставляем все, включая пустые
        # но пометим пустые
        df["_row_empty"] = ~mask
    else:
        df["_row_empty"] = True

    sheet.data = df
    logger.info("ЗАДАНИЕ «%s»: %s строк данных", sheet.name, len(df))
    return df


def _cell(row: pd.Series, col: str | None) -> str:
    if not col or col not in row.index:
        return ""
    val = row[col]
    if val is None or (isinstance(val, float) and pd.isna(val)):
        return ""
    s = str(val).strip()
    return "" if s.lower() in {"nan", "none"} else s
